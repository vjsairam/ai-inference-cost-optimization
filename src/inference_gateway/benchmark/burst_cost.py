"""Reconcile a burst with its operator-supplied, treatment-specific billing ledger."""

from __future__ import annotations

import argparse
import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Node(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    billed_seconds: Decimal = Field(gt=0)
    idle_seconds: Decimal = Field(ge=0)
    hourly_usd: Decimal = Field(gt=0)

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.idle_seconds > self.billed_seconds:
            raise ValueError("Idle time exceeds billed time")
        return self


class Ledger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    started: str
    # The runner can't tell a real backend from a mock behind HTTPS, so the operator states it.
    live_backend: Literal[True]
    nodes: list[Node]
    managed_usd: Decimal = Field(ge=0)
    other_usd: Decimal = Field(ge=0)


def reconcile(summary: dict[str, Any], ledger: Ledger) -> dict[str, Any]:
    if summary["started"] != ledger.started or summary["evidence"] != "gateway":
        raise ValueError("Only a matching gateway run may be billed")
    if len({n.name for n in ledger.nodes}) != len(ledger.nodes):
        raise ValueError("Duplicate GPU node")
    if summary["mode"] == "private":
        if not ledger.nodes or ledger.managed_usd:
            raise ValueError("Private billing requires GPU nodes and no managed charges")
    elif summary["mode"] != "managed" or ledger.nodes or ledger.managed_usd <= 0:
        raise ValueError("Expected managed billing only")
    successes = summary["offered"] - summary["errors"]
    correct = summary["correct"]
    if not 0 <= correct <= successes <= summary["offered"] or not summary["offered"]:
        raise ValueError("Invalid run totals")
    gpu = sum((n.billed_seconds * n.hourly_usd / 3600 for n in ledger.nodes), Decimal(0))
    idle = sum((n.idle_seconds * n.hourly_usd / 3600 for n in ledger.nodes), Decimal(0))
    total = gpu + ledger.managed_usd + ledger.other_usd
    return dict(
        started=ledger.started,
        bill_usd=total,
        idle_usd=idle,
        cost_per_success_usd=total / successes if successes else None,
        cost_per_correct_usd=total / correct if correct else None,
        checks_passed=summary["checks_passed"],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("summary", type=Path)
    parser.add_argument("ledger", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            reconcile(
                json.loads(args.summary.read_text()),
                Ledger.model_validate_json(args.ledger.read_text()),
            ),
            indent=2,
            default=str,
        )
    )
