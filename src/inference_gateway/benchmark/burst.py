"""Fixed arrivals through the same gateway and classification evaluator as T5."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from inference_gateway.api import create_app
from inference_gateway.benchmark.capacity import percentile
from inference_gateway.benchmark.datasets import load_dataset
from inference_gateway.benchmark.harness import BenchmarkHarness
from inference_gateway.benchmark.local import local_adapters
from inference_gateway.benchmark.models import load_scenario
from inference_gateway.benchmark.slo import load_slo
from inference_gateway.config import load_gateway_config
from inference_gateway.models import DataClass
from inference_gateway.security import ApiKeyEntry, AuthConfig, hash_api_key

SCENARIOS = {"private": "t5-autoscale", "managed": "t0-managed-baseline"}


def summarize(rows: list[dict[str, Any]], elapsed: float, seconds: int) -> dict[str, Any]:
    successful = [r for r in rows if r["ok"]]
    correct = sum(bool(r["correct"]) for r in successful)
    times = [r["total_ms"] for r in rows]
    ttfts = [r["ttft_ms"] for r in successful if r.get("ttft_ms") is not None]
    return dict(
        offered=len(rows),
        errors=len(rows) - len(successful),
        correct=correct,
        p95_ms=percentile(times, 0.95),
        p99_ms=percentile(times, 0.99),
        p95_ttft_ms=percentile(ttfts, 0.95),
        p95_dispatch_lag_ms=percentile([r["lag_ms"] for r in rows], 0.95),
        elapsed_s=round(elapsed, 4),
        drain_s=round(max(0.0, elapsed - seconds), 4),
        successful_rps=round(len(successful) / max(seconds, elapsed), 4),
    )


async def replay(
    seconds: int,
    rps: int,
    concurrency: int,
    mode: str,
    endpoint: str | None = None,
    deadline_s: float = 6.0,
    results_root: Path = Path("results/local"),
) -> dict[str, Any]:
    timeout = deadline_s
    if not (
        1 <= seconds <= 900
        and 1 <= rps <= 1000
        and rps * seconds <= 100_000
        and 1 <= concurrency <= 1024
        and 0 < timeout <= 120
        and math.isfinite(timeout)
    ):
        raise ValueError("Invalid load, duration or deadline")
    path = Path(f"benchmark/scenarios/cloud/{SCENARIOS[mode]}.yaml")
    scenario = load_scenario(path)
    if mode == "managed" and scenario.data_class != DataClass.PUBLIC:
        raise ValueError("Managed replay requires a public scenario")
    root = Path.cwd()
    dataset = load_dataset(scenario.dataset, root=root)
    key = "in-process-replay"
    if endpoint:
        parsed = urlparse(endpoint)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Use a verified HTTPS gateway")
        key = os.environ["GATEWAY_API_KEY"]
        client = httpx.AsyncClient(
            base_url=endpoint,
            timeout=timeout,
            trust_env=False,
            limits=httpx.Limits(max_connections=concurrency),
        )
    else:
        config = load_gateway_config(root / scenario.pricing_config, root / scenario.timeout_config)
        auth = AuthConfig(keys=[ApiKeyEntry(sha256=hash_api_key(key), team="replay")])
        app = create_app(config, auth, adapters=local_adapters(dataset))
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway.local"
        )
    harness = BenchmarkHarness(
        repository_root=root,
        scenario_path=path,
        base_url=str(client.base_url),
        api_key=key,
        client=client,
    )
    harness._classification_labels = tuple(
        sorted({i.target for i in dataset.items if isinstance(i.target, str)})
    )
    samples = harness._select_items(dataset, scenario)
    now = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    output = results_root / f"burst-{mode}-{now}"
    output.mkdir(parents=True)
    metadata = dict(
        started=now,
        seconds=seconds,
        rps=rps,
        concurrency=concurrency,
        timeout_s=timeout,
        mode=mode,
        evidence="gateway" if endpoint else "local-mock",
        dataset_sha256=dataset.checksum,
        source=harness.repository_state.sha,
        dirty=harness.repository_state.dirty,
        scenario=scenario.id,
    )
    (output / "settings.json").write_text(json.dumps(metadata, indent=2) + "\n")
    lanes = asyncio.Semaphore(concurrency)
    clock = asyncio.get_running_loop().time
    begin = clock()

    async def send(index: int, due: float) -> dict[str, Any]:
        row: dict[str, Any] = dict(index=index, due_s=index / rps, ok=False, correct=False)
        try:
            async with asyncio.timeout_at(due + timeout):
                async with lanes:
                    row["lag_ms"] = max(0, clock() - due) * 1000
                    if clock() >= due + timeout:
                        raise TimeoutError
                    record = await harness._request(
                        client,
                        scenario,
                        samples[index % len(samples)],
                        1 + index // len(samples),
                        now,
                        index,
                        measured=True,
                    )
                    if record is None:
                        raise RuntimeError("Missing request evidence")
                    expected = "private-" if mode == "private" else "managed-"
                    if record.error_class is None and not (record.provider or "").startswith(
                        expected
                    ):
                        raise RuntimeError("Request served by an unexpected provider")
                    row.update(
                        ok=record.error_class is None,
                        correct=record.task_correct,
                        error=record.error_class,
                        provider=record.provider,
                        ttft_ms=None if record.ttft_ms is None else record.ttft_ms + row["lag_ms"],
                        task=record.dataset_item_id,
                    )
        except (TimeoutError, httpx.HTTPError) as exc:
            row.update(error=type(exc).__name__)
        row["total_ms"] = (clock() - due) * 1000
        row.setdefault("lag_ms", row["total_ms"])
        if row["total_ms"] > timeout * 1000:
            row.update(ok=False, correct=False, error="deadline")
        return row

    async with client:
        tasks = []
        async with asyncio.TaskGroup() as group:
            for index in range(seconds * rps):
                due = begin + index / rps
                await asyncio.sleep(max(0.0, due - clock()))
                tasks.append(group.create_task(send(index, due)))
    elapsed = clock() - begin
    rows = [t.result() for t in tasks]
    (output / "arrivals.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    summary = {**metadata, **summarize(rows, elapsed, seconds)}
    target = load_slo(root / scenario.slo_config)[0].require_cell(scenario.slo_cell)
    summary["slo_cell"] = scenario.slo_cell
    summary["checks_passed"] = (
        summary["errors"] / summary["offered"] <= float(target.max_error_rate)
        and summary["correct"] / summary["offered"] >= float(target.min_quality_rate or 0)
        and summary["p95_ms"] <= target.p95_e2e_ms
        and summary["p95_ttft_ms"] is not None
        and summary["p95_ttft_ms"] <= target.p95_ttft_ms
        and all(r.get("ttft_ms") is not None for r in rows if r["ok"])
    )
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, choices=[1, 30, 120, 300, 900], default=30)
    parser.add_argument("--rps", type=int, default=10)
    parser.add_argument("--concurrency", type=int, default=64)
    parser.add_argument("--mode", choices=SCENARIOS, default="private")
    parser.add_argument("--gateway")
    parser.add_argument("--timeout", type=float, default=6)
    args = parser.parse_args()
    result = asyncio.run(
        replay(args.seconds, args.rps, args.concurrency, args.mode, args.gateway, args.timeout)
    )
    print(json.dumps(result, indent=2))
    if not result["checks_passed"]:
        raise SystemExit(2)
