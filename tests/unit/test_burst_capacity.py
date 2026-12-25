from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import yaml

from inference_gateway.benchmark.burst import replay, summarize
from inference_gateway.benchmark.capacity import Plan, forecast, grid, percentile

CONFIG = yaml.safe_load(Path("config/capacity.example.yaml").read_text())


def plan(**overrides: object) -> Plan:
    return Plan.model_validate({**CONFIG, **overrides})


def test_queue_timing_and_billing():
    p = plan()
    one = forecast(p, 30, "vllm", "one")
    for policy in ("reactive", "cached", "node-cold"):
        other = forecast(p, 30, "vllm", policy)
        assert other["second_tasks"] == 0 and other["missed"] == one["missed"]
        assert other["cost_usd"] > one["cost_usd"]
    assert forecast(p, 30, "vllm", "reactive")["ready_s"] == 470
    assert forecast(p, 30, "vllm", "cached")["ready_s"] == 191.714
    assert forecast(p, 30, "vllm", "node-cold")["ready_s"] == 650
    assert forecast(p, 30, "vllm", "scheduled")["missed"] == 0
    assert forecast(p, 30, "vllm", "two-warm")["missed"] == 0


def test_long_burst_and_boundaries():
    p = plan()
    warm = forecast(p, 900, "vllm", "reactive")
    fast = forecast(p, 900, "vllm", "cached")
    assert fast["second_tasks"] > warm["second_tasks"] > 0
    assert fast["missed"] < warm["missed"]
    assert percentile([], 0.95) is None
    assert percentile([0.5, 1, 3], 0.99) == 3


def test_reactive_replicas_do_not_turn_off_billed_nodes():
    p = plan(arrival_rps=5)
    assert (
        forecast(p, 30, "vllm", "one")["cost_usd"]
        == forecast(p, 30, "vllm", "node-cold")["cost_usd"]
    )
    assert (
        forecast(p, 30, "vllm", "two-warm")["cost_usd"]
        == forecast(p, 30, "vllm", "reactive")["cost_usd"]
    )


def test_managed_is_opt_in():
    for classification in ("restricted", "internal", "confidential"):
        with pytest.raises(ValueError):
            forecast(plan(data_class=classification), 30, "managed", "managed")
    p = plan(data_class="public", durations=[30])
    assert len(grid(p)) == 13
    assert grid(p)[-1]["idle_usd"] == 0


@pytest.mark.parametrize(
    "change",
    [
        dict(arrival_rps=0),
        dict(image_seconds=999),
        dict(durations=[30, 30]),
        dict(deadline_s=-1),
        dict(gpu_hourly_usd=float("nan")),
        dict(scheduled_lead_seconds=9999),
        dict(engines={}),
    ],
)
def test_bad_plan(change):
    with pytest.raises(ValueError):
        plan(**change)


def test_response_exactly_at_the_deadline_is_on_time():
    engine = dict(rps=10, latency_s=0.2, quality=1)
    p = plan(durations=[1], arrival_rps=20, deadline_s=0.3, engines={"vllm": engine})
    assert forecast(p, 1, "vllm", "one")["on_time"] == 3


def test_long_run_at_capacity_does_not_drift_past_the_deadline():
    engine = dict(rps=500, latency_s=0.8, quality=1)
    p = plan(durations=[900], arrival_rps=500, deadline_s=0.8, engines={"vllm": engine})
    assert forecast(p, 900, "vllm", "one")["missed"] == 0


def test_minimum_billing_counts_as_idle():
    engine = dict(rps=10, latency_s=0.2, quality=1)
    p = plan(
        durations=[30],
        arrival_rps=11,
        decision_seconds=1,
        ready_seconds=1,
        image_seconds=0,
        node_seconds=0,
        cooldown_seconds=0,
        engines={"vllm": engine},
    )
    cold, one = forecast(p, 30, "vllm", "node-cold"), forecast(p, 30, "vllm", "one")
    rate = p.gpu_hourly_usd / 3600
    assert cold["cost_usd"] == pytest.approx(one["cost_usd"] + 60 * rate, abs=1e-5)
    lifetime = 30 + cold["drain_s"] - 1
    before_and_after = 900 + 900 - cold["drain_s"]
    assert cold["idle_usd"] == pytest.approx((before_and_after + 60 - lifetime) * rate, abs=1e-5)


def test_no_success_is_unpriced():
    row = forecast(plan(deadline_s=0.1), 30, "sglang", "one")
    assert row["missed"] == row["offered"]
    assert row["usd_per_correct"] is None and row["usd_per_success"] is None


@pytest.mark.parametrize("mode", ["managed", "private"])
async def test_gateway_replay(mode, tmp_path):
    result = await replay(1, 5, 2, mode, results_root=tmp_path)
    assert result["checks_passed"]
    assert result["evidence"] == "local-mock"
    assert result["correct"] == result["offered"] == 5
    output = tmp_path / f"burst-{mode}-{result['started']}"
    data = [json.loads(line) for line in (output / "arrivals.jsonl").read_text().splitlines()]
    assert [r["due_s"] for r in data] == [0, 0.2, 0.4, 0.6, 0.8]
    assert all(r["provider"].startswith(mode + "-") for r in data)


async def test_deadlines_count_queued_work(monkeypatch, tmp_path):
    async def stalled(*args, **kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr("inference_gateway.benchmark.burst.BenchmarkHarness._request", stalled)
    out = await replay(1, 10, 1, "private", deadline_s=0.15, results_root=tmp_path)
    assert not out["checks_passed"]
    assert out["errors"] == out["offered"] == 10
    assert out["successful_rps"] == 0 and out["p95_ttft_ms"] is None


async def test_no_insecure_gateway():
    with pytest.raises(ValueError):
        await replay(1, 1, 1, "private", "http://gateway.test")
    with pytest.raises(ValueError):
        await replay(900, 1000, 1, "private")


def test_latency_count_includes_errors():
    result = summarize(
        [
            dict(ok=False, total_ms=6000, lag_ms=10),
            dict(ok=True, correct=False, total_ms=25, lag_ms=1),
        ],
        1.5,
        1,
    )
    assert result["errors"] == 1 and result["correct"] == 0
    assert result["p99_ms"] == 6000 and result["drain_s"] == 0.5


def test_capacity_render():
    import runpy

    render = runpy.run_path("scripts/render_capacity.py")["render"]

    def by_kind(policy, **kw):
        return {doc["kind"]: doc["spec"] for doc in render(policy, **kw)}

    single = by_kind("one")
    assert single["Deployment"]["replicas"] == 1
    assert by_kind("two-warm")["Deployment"]["replicas"] == 2
    for policy in ("cached", "reactive", "node-cold", "scheduled"):
        docs = by_kind(policy, node_class="test-l4")
        assert "replicas" not in docs["Deployment"]
        assert docs["ScaledObject"]["maxReplicaCount"] == 2
        if policy in ("node-cold", "scheduled"):
            assert docs["NodePool"]["limits"]["nvidia.com/gpu"] == "1"
        if policy == "scheduled":
            assert docs["ScaledObject"]["triggers"][-1]["type"] == "cron"
        if policy == "cached":
            assert (
                docs["DaemonSet"]["template"]["spec"]["containers"][0]["image"]
                == docs["Deployment"]["template"]["spec"]["containers"][0]["image"]
            )
    with pytest.raises(ValueError):
        render("node-cold")
    with pytest.raises(ValueError):
        render("reactive", "sglang")
    with pytest.raises(ValueError):
        render("one", "sglang", "sglang:latest")
    manifest = by_kind("one", engine="sglang", image="example/sglang@sha256:" + "a" * 64)
    assert (
        "sglang.launch_server"
        in manifest["Deployment"]["template"]["spec"]["containers"][0]["command"]
    )


@pytest.mark.parametrize("duration", [300, 900])
async def test_long_schedules_with_virtual_arrivals(monkeypatch, duration, tmp_path):
    # Advance only the arrival clock. Provider calls still traverse the local ASGI gateway.
    import inference_gateway.benchmark.burst as burst

    real_sleep = asyncio.sleep
    actual_loop = asyncio.get_running_loop()

    class Timeline:
        now = actual_loop.time()

        def time(self):
            return self.now

    clock = Timeline()

    class Accelerated:
        Semaphore = asyncio.Semaphore
        TaskGroup = asyncio.TaskGroup

        def get_running_loop(self):
            return clock

        def timeout_at(self, due):
            return asyncio.timeout(due - clock.time())

        async def sleep(self, delay):
            if delay > 0:
                while len(asyncio.all_tasks()) > 1:
                    await real_sleep(0)
            clock.now += delay
            await real_sleep(0)

    monkeypatch.setattr(burst, "asyncio", Accelerated())
    async with asyncio.timeout(90):
        result = await replay(duration, 1, 1, "private", results_root=tmp_path)
    assert result["offered"] == result["correct"] == duration
    assert result["elapsed_s"] == duration - 1


def test_billing_from_operator_ledger():
    from decimal import Decimal

    from inference_gateway.benchmark.burst_cost import Ledger, reconcile

    summary = dict(
        started="fixture",
        evidence="gateway",
        mode="private",
        offered=110,
        errors=10,
        correct=80,
        checks_passed=False,
    )
    node = dict(name="gpu-1", billed_seconds=3600, idle_seconds=900, hourly_usd="0.80")
    data = dict(
        started="fixture", live_backend=True, nodes=[node], managed_usd="0", other_usd="0.20"
    )
    result = reconcile(summary, Ledger(**data))
    assert result["bill_usd"] == 1 and result["idle_usd"] == Decimal("0.20")
    assert result["cost_per_success_usd"] == Decimal("0.01")
    assert result["cost_per_correct_usd"] == Decimal("0.0125")
    assert not result["checks_passed"]
    for change in (
        dict(nodes=[]),
        dict(managed_usd="1"),
        dict(nodes=[node, node]),
        dict(started="wrong"),
        dict(live_backend=False),
        dict(nodes=[dict(node, idle_seconds=3700)]),
    ):
        with pytest.raises(ValueError):
            reconcile(summary, Ledger(**{**data, **change}))
    with pytest.raises(ValueError):
        reconcile({**summary, "evidence": "local-mock"}, Ledger(**data))
    managed = {**summary, "mode": "managed", "errors": 110, "correct": 0}
    out = reconcile(managed, Ledger(**{**data, "nodes": [], "managed_usd": "1.00"}))
    assert out["bill_usd"] == Decimal("1.20") and out["cost_per_correct_usd"] is None


def test_planning_artifact_matches_example():
    import csv
    import io

    rows = grid(plan())
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    assert len(rows) == 48
    assert stream.getvalue() == Path("docs/decision-brief/capacity-model.csv").read_text()
