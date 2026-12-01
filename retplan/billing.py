"""Delayed billing and reconciliation.

The simulation records *estimated* daily cost as it happens. Real bills arrive
in fixed cycles, delayed by ``delay_days`` and adjusted by a per-region
correction multiplier plus fixed fees. This module synthesises those bills and
reconciles them against the estimates, producing the billing error.
"""
from __future__ import annotations

from dataclasses import dataclass

from .models import Scenario
from .engine import SimResult, TIERS


@dataclass
class BillRow:
    bill_id: str
    cycle_start_day: int
    cycle_end_day: int
    arrival_day: int
    region: str
    estimated: float
    actual: float
    delta: float
    error_pct: float
    status: str  # "settled" | "pending"


def build_bills(scenario: Scenario, result: SimResult) -> list[BillRow]:
    s = scenario
    b = s.billing
    rows: list[BillRow] = []
    day_cost = {d.day: d for d in result.days}

    cycle = 0
    for start in range(0, s.horizon_days, b.cycle_days):
        end = min(start + b.cycle_days, s.horizon_days)
        arrival = start + b.cycle_days + b.delay_days
        for region in s.regions:
            estimated = 0.0
            for day in range(start, end):
                rec = day_cost[day]
                estimated += sum(rec.region_tier_usage[region][t].cost
                                 for t in TIERS)
            factor = b.correction.get(region, 1.0)
            fixed = b.fixed_fee.get(region, 0.0)
            actual = estimated * factor + fixed
            delta = actual - estimated
            error_pct = (delta / estimated * 100.0) if estimated > 0 else 0.0
            rows.append(BillRow(
                bill_id=f"C{cycle:02d}-{region}",
                cycle_start_day=start,
                cycle_end_day=end - 1,
                arrival_day=arrival,
                region=region,
                estimated=round(estimated, 2),
                actual=round(actual, 2),
                delta=round(delta, 2),
                error_pct=round(error_pct, 2),
                status=("settled" if arrival < s.horizon_days
                        else "pending"),
            ))
        cycle += 1
    return rows


def reconcile(scenario: Scenario, result: SimResult) -> dict:
    rows = build_bills(scenario, result)
    settled = [r for r in rows if r.status == "settled"]
    pending = [r for r in rows if r.status == "pending"]
    est = sum(r.estimated for r in settled)
    act = sum(r.actual for r in settled)
    pend_est = sum(r.estimated for r in pending)
    abs_pct = (abs(act - est) / est * 100.0) if est > 0 else 0.0
    signed_pct = ((act - est) / est * 100.0) if est > 0 else 0.0
    worst = max(settled, key=lambda r: abs(r.error_pct), default=None)
    return {
        "rows": rows,
        "settled_bills": len(settled),
        "pending_bills": len(pending),
        "settled_estimated": round(est, 2),
        "settled_actual": round(act, 2),
        "pending_estimated": round(pend_est, 2),
        "total_delta": round(act - est, 2),
        "signed_error_pct": round(signed_pct, 2),
        "abs_error_pct": round(abs_pct, 2),
        "worst_bill": (None if worst is None else {
            "bill_id": worst.bill_id,
            "region": worst.region,
            "error_pct": worst.error_pct,
            "delta": worst.delta,
        }),
        "delay_days": scenario.billing.delay_days,
        "cycle_days": scenario.billing.cycle_days,
    }
