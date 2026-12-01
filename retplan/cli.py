"""Command-line entry point.

Examples
--------
python -m retplan run --demo --outdir out/
python -m retplan run --scenario plan.json --outdir out/
python -m retplan dump-demo --out demo.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .billing import reconcile
from .engine import run_simulation
from .report import full_payload, render_markdown
from .scenario import build_demo, load_scenario


def _cmd_run(args) -> int:
    scenario = build_demo() if args.demo else load_scenario(args.scenario)
    results = {
        strategy: run_simulation(scenario, strategy)
        for strategy in ("per_region", "global")
    }
    os.makedirs(args.outdir, exist_ok=True)

    payload = full_payload(scenario, results)
    json_path = os.path.join(args.outdir, "report.json")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)

    md_path = os.path.join(args.outdir, "report.md")
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(render_markdown(scenario, results))

    # Console summary.
    print(f"scenario : {scenario.name} ({scenario.horizon_days} days)")
    for name, res in results.items():
        rec = reconcile(scenario, res)
        lb = res.lookback
        windows = ", ".join(
            f"{x.region}:{x.covered_days}/{x.total_ingest_days}天可回查"
            for x in lb)
        print(f"\n[{name}]")
        print(f"  total estimated cost : {res.totals['total_estimated_cost']}")
        print(f"  overspend days       : {res.totals['overspend_days']} "
              f"(excess {res.totals['total_excess_cost']})")
        print(f"  capacity deletions   : "
              f"{res.totals['capacity_deleted_gb']} GB")
        print(f"  hard-cap breach days : {res.totals['breach_days']}")
        print(f"  lookback             : {windows}")
        print(f"  billing abs error    : {rec['abs_error_pct']}% "
              f"({rec['settled_bills']} settled, {rec['pending_bills']} "
              f"pending)")
    print(f"\nwrote {json_path}\nwrote {md_path}")
    return 0


def _cmd_dump_demo(args) -> int:
    scenario = build_demo()
    payload = {
        "name": scenario.name,
        "horizon_days": scenario.horizon_days,
        "start_date": scenario.start_date.isoformat(),
        "regions": scenario.regions,
        "tier_rule": scenario.tier_rule.__dict__,
        "retention_days": scenario.retention_days,
        "sample_fraction": scenario.sample_fraction,
        "pricing": scenario.pricing,
        "ingest": [r.__dict__ for r in scenario.ingest],
        "migrations": [m.__dict__ for m in scenario.migrations],
        "quota_changes": [q.__dict__ for q in scenario.quota_changes],
        "sampling": [s.__dict__ for s in scenario.sampling],
        "billing": scenario.billing.__dict__,
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    print(f"wrote {args.out}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="retplan",
        description="Log retention planning tool: tier budgets, migration "
                    "dual occupancy, protected controls, delayed billing "
                    "and per-region vs global quota strategies.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="run both strategies and write report")
    src = p_run.add_mutually_exclusive_group(required=True)
    src.add_argument("--demo", action="store_true",
                     help="use the built-in deterministic demo scenario")
    src.add_argument("--scenario", metavar="PATH",
                     help="path to a scenario JSON file")
    p_run.add_argument("--outdir", default="out",
                       help="output directory (default: ./out)")
    p_run.set_defaults(func=_cmd_run)

    p_dump = sub.add_parser("dump-demo",
                            help="write the demo scenario definition as JSON")
    p_dump.add_argument("--out", default="demo_scenario.json")
    p_dump.set_defaults(func=_cmd_dump_demo)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
