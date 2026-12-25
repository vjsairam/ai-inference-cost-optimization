"""Finite burst sensitivity analysis. All results are modeled, including engine comparisons."""

from __future__ import annotations

import argparse
import csv
import math
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, PositiveFloat, PositiveInt, model_validator

from inference_gateway.models import DataClass

Policy = Literal["one", "two-warm", "reactive", "cached", "node-cold", "scheduled", "managed"]
POLICIES: tuple[Policy, ...] = ("one", "two-warm", "reactive", "cached", "node-cold", "scheduled")


class Inputs(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Engine(Inputs):
    rps: PositiveFloat
    latency_s: PositiveFloat
    quality: float = Field(ge=0, le=1)


class Managed(Engine):
    usd_per_request: PositiveFloat


class Plan(Inputs):
    durations: list[PositiveInt] = Field(min_length=1)
    arrival_rps: PositiveInt
    gpu_hourly_usd: PositiveFloat
    idle_before_seconds: PositiveInt
    idle_after_seconds: PositiveInt
    decision_seconds: PositiveFloat
    ready_seconds: PositiveFloat
    image_seconds: float = Field(ge=0)
    node_seconds: float = Field(ge=0)
    scheduled_lead_seconds: float = Field(ge=0)
    cooldown_seconds: float = Field(ge=0)
    deadline_s: PositiveFloat
    data_class: DataClass
    engines: dict[str, Engine] = Field(min_length=1)
    managed: Managed

    @model_validator(mode="after")
    def check(self) -> Plan:
        if self.image_seconds > self.ready_seconds:
            raise ValueError("Image time exceeds readiness")
        if self.scheduled_lead_seconds > self.idle_before_seconds:
            raise ValueError("Scheduled start falls outside the cost window")
        if max(self.durations) * self.arrival_rps > 2_000_000:
            raise ValueError("Too many arrivals per cell")
        if len(set(self.durations)) != len(self.durations):
            raise ValueError("Duplicate durations")
        return self


def percentile(values: list[float], quantile: float) -> float | None:
    if not values:
        return None
    return round(sorted(values)[math.ceil(len(values) * quantile) - 1], 4)


def forecast(plan: Plan, duration: int, name: str, policy: Policy) -> dict[str, object]:
    if duration not in plan.durations or policy not in (*POLICIES, "managed"):
        raise ValueError("Unknown cell")
    managed = policy == "managed"
    if managed and (plan.data_class != DataClass.PUBLIC or name != "managed"):
        raise ValueError("Managed comparison requires public data")
    engine = plan.managed if managed else plan.engines[name]
    count = duration * plan.arrival_rps
    start, end = -plan.idle_before_seconds, duration + plan.idle_after_seconds
    # Each lane admits a request every 1/rps and produces it after a fixed service delay.
    # FIFO assigns each arrival to the earliest available lane. Timed-out work is retained.
    available = [0.0]
    second_start = None
    ready = None
    if policy in {"two-warm", "reactive", "cached"}:
        second_start = float(start)
    if policy == "two-warm":
        second_start, ready = float(start), 0.0
    elif policy == "scheduled":
        second_start = -plan.scheduled_lead_seconds
        ready = max(0.0, second_start + plan.node_seconds + plan.ready_seconds)
    elif policy in {"reactive", "cached", "node-cold"} and plan.arrival_rps > engine.rps:
        second_start = plan.decision_seconds if policy == "node-cold" else float(start)
        ready = plan.decision_seconds + plan.ready_seconds
        if policy == "cached":
            ready -= plan.image_seconds
        if policy == "node-cold":
            ready += plan.node_seconds
    if ready is not None:
        available.append(ready)
    # Count admissions from the start of each busy period, as repeated additions would drift.
    busy = [(t, 0) for t in available]
    waits: list[float] = []
    accepted = []
    counts = [0] * len(available)
    for i in range(count):
        arrival = i / plan.arrival_rps
        lane = 0 if len(available) == 1 or available[0] <= available[1] else 1
        admitted = max(available[lane], arrival)
        since, served = busy[lane] if admitted == available[lane] else (admitted, 0)
        busy[lane] = (since, served + 1)
        available[lane] = since + (served + 1) / engine.rps
        counts[lane] += 1
        response = admitted - arrival + engine.latency_s
        waits.append(response)
        # Allow for float rounding exactly at the deadline.
        if response <= plan.deadline_s + 1e-9:
            accepted.append(response)
    finished = (
        max(t for t, n in zip(available, counts, strict=True) if n)
        - 1 / engine.rps
        + engine.latency_s
    )
    horizon = max(float(end), finished)
    idle = 0.0
    if managed:
        total = count * plan.managed.usd_per_request
    else:
        billed = horizon - start
        idle = plan.idle_before_seconds + max(0.0, horizon - finished)
        if second_start is not None and ready is None:
            billed += horizon - start
            idle += horizon - start
        if second_start is not None and ready is not None:
            if policy in {"node-cold", "scheduled"}:
                stop = max(finished, ready) + plan.cooldown_seconds
                lifetime = stop - second_start
                billed += max(60.0, lifetime)
                idle += max(0.0, stop - max(finished, ready)) + max(0.0, 60.0 - lifetime)
                if policy == "scheduled":
                    idle += max(0.0, -second_start - plan.node_seconds - plan.ready_seconds)
            else:
                billed += horizon - start
                idle += horizon - max(finished, ready) if horizon > ready else 0
                idle += plan.idle_before_seconds
                if policy in {"reactive", "cached"}:
                    idle += min(horizon, plan.decision_seconds)
        total = billed * plan.gpu_hourly_usd / 3600
        idle *= plan.gpu_hourly_usd / 3600
    correct = len(accepted) * engine.quality
    return dict(
        engine=name,
        policy=policy,
        seconds=duration,
        offered=count,
        ready_s=round(ready, 3) if ready is not None else None,
        second_tasks=counts[1] if len(counts) > 1 else 0,
        on_time=len(accepted),
        missed=count - len(accepted),
        quality=engine.quality,
        p95_s=percentile(waits, 0.95),
        p99_s=percentile(waits, 0.99),
        drain_s=round(max(0.0, finished - duration), 3),
        on_time_rps=round(len(accepted) / max(finished, duration), 3),
        idle_usd=round(idle, 6),
        cost_usd=round(total, 6),
        usd_per_success=round(total / len(accepted), 9) if accepted else None,
        usd_per_correct=round(total / correct, 9) if correct else None,
        evidence="model",
    )


def grid(plan: Plan) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for seconds in plan.durations:
        rows.extend(forecast(plan, seconds, name, p) for name in plan.engines for p in POLICIES)
        if plan.data_class == DataClass.PUBLIC:
            rows.append(forecast(plan, seconds, "managed", "managed"))
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", type=Path, default=Path("config/capacity.example.yaml"))
    parser.add_argument("--output", type=Path, default=Path("results/local/capacity.csv"))
    args = parser.parse_args()
    rows = grid(Plan.model_validate(yaml.safe_load(args.plan.read_text())))
    args.output.parent.mkdir(exist_ok=True, parents=True)
    with args.output.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"Modeled {len(rows)} cells in {args.output}")


if __name__ == "__main__":
    main()
