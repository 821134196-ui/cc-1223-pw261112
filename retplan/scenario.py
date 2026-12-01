"""Built-in deterministic demo scenario and JSON scenario loader."""
from __future__ import annotations

import json
from datetime import date

from .models import (
    BillingRule,
    IngestRecord,
    Migration,
    QuotaChange,
    SamplingRule,
    Scenario,
    TierRule,
)


def build_demo() -> Scenario:
    """90-day, two-region scenario exercising every mechanism.

    * two regions r-a / r-b with different tier pricing
    * control batches every 10 days; sampling is frozen for 28 days, so some
      controls age past retention while unsampled and must be protected
    * five cross-region migrations with 12-day dual-occupancy windows
    * a quota cut in r-b on day 50 (capacity + tier budgets)
    * 30-day bills arriving 10 days late with per-region correction factors
    """
    horizon = 90
    start = date(2026, 9, 1)
    regions = ["r-a", "r-b"]
    tier_rule = TierRule(index_days=3, hot_days=12)
    retention = 45
    sample_fraction = 0.25

    pricing = {
        "r-a": {"index": 0.08, "hot": 0.04, "archive": 0.012},
        "r-b": {"index": 0.06, "hot": 0.03, "archive": 0.009},
    }

    ingest: list[IngestRecord] = []
    control_ids = []
    for day in range(horizon):
        # Deterministic volume pattern (no RNG needed): smooth weekly wave.
        wave = 1.0 + 0.15 * ((day % 7) / 6.0)
        for region, base in (("r-a", 600.0), ("r-b", 450.0)):
            size = round(base * wave, 1)
            is_control = (region == "r-a" and day >= 3
                          and (day - 3) % 10 == 0)
            bid = None
            if is_control:
                bid = f"ctrl-d{day:03d}"
                control_ids.append(bid)
            ingest.append(IngestRecord(day=day, region=region,
                                       size_gb=size, control=is_control,
                                       batch_id=bid))

    # Cross-region migrations: r-a -> r-b, 12-day dual occupancy each.
    migrations = [
        Migration(batch_id=f"r-a-d{start_day:03d}-00",
                  src_region="r-a", dst_region="r-b",
                  start_day=start_day, duration_days=12)
        for start_day in (20, 31, 42, 53, 64)
    ]

    quota_changes = [
        QuotaChange(day=0, region="r-a", capacity_gb=42000.0,
                    tier_budgets={"index": 170.0, "hot": 330.0,
                                  "archive": 260.0}),
        QuotaChange(day=0, region="r-b", capacity_gb=36000.0,
                    tier_budgets={"index": 110.0, "hot": 210.0,
                                  "archive": 150.0}),
        # r-b budget/capacity cut on day 50.
        QuotaChange(day=50, region="r-b", capacity_gb=28000.0,
                    tier_budgets={"index": 90.0, "hot": 165.0,
                                  "archive": 120.0}),
    ]

    # Weekly sampling, frozen between day 27 and day 55 (inclusive gap:
    # rules at day 26 then day 56). Controls passing retention in that
    # window must be retained as protected records.
    sampling = []
    for region in regions:
        for day in range(5, 90, 7):
            if 27 <= day <= 55:
                continue
            sampling.append(SamplingRule(day=day, region=region,
                                         max_age_days=14, rate=0.5))

    billing = BillingRule(
        cycle_days=30,
        delay_days=10,
        correction={"r-a": 1.08, "r-b": 0.96},
        fixed_fee={"r-a": 5.0, "r-b": 3.0},
    )

    return Scenario(
        name="demo-two-region-90d",
        horizon_days=horizon,
        start_date=start,
        regions=regions,
        tier_rule=tier_rule,
        retention_days=retention,
        pricing=pricing,
        ingest=ingest,
        migrations=migrations,
        quota_changes=quota_changes,
        sampling=sampling,
        billing=billing,
        sample_fraction=sample_fraction,
        seed=42,
    )


def load_scenario(path: str) -> Scenario:
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    return _from_dict(raw)


def _from_dict(raw: dict) -> Scenario:
    required = ["name", "horizon_days", "start_date", "regions",
                "tier_rule", "retention_days", "pricing", "ingest",
                "quota_changes", "billing"]
    for key in required:
        if key not in raw:
            raise ValueError(f"scenario JSON missing required field: {key}")

    tier_rule = TierRule(**raw["tier_rule"])
    ingest = [IngestRecord(**r) for r in raw["ingest"]]
    migrations = [Migration(**m) for m in raw.get("migrations", [])]
    quota_changes = [QuotaChange(**q) for q in raw["quota_changes"]]
    sampling = [SamplingRule(**s) for s in raw.get("sampling", [])]
    billing_raw = dict(raw["billing"])
    billing_raw.setdefault("fixed_fee", {})
    billing = BillingRule(**billing_raw)

    sc = Scenario(
        name=raw["name"],
        horizon_days=int(raw["horizon_days"]),
        start_date=date.fromisoformat(raw["start_date"]),
        regions=list(raw["regions"]),
        tier_rule=tier_rule,
        retention_days=int(raw["retention_days"]),
        pricing=raw["pricing"],
        ingest=ingest,
        migrations=migrations,
        quota_changes=quota_changes,
        sampling=sampling,
        billing=billing,
        sample_fraction=float(raw.get("sample_fraction", 0.25)),
        seed=int(raw.get("seed", 42)),
    )
    _validate(sc)
    return sc


def _validate(sc: Scenario):
    if sc.horizon_days <= 0:
        raise ValueError("horizon_days must be positive")
    if not sc.regions:
        raise ValueError("at least one region required")
    for region in sc.regions:
        if region not in sc.pricing:
            raise ValueError(f"missing pricing for region {region!r}")
        for tier in ("index", "hot", "archive"):
            if tier not in sc.pricing[region]:
                raise ValueError(
                    f"missing price for {region!r}/{tier!r}")
        if not any(q.region == region and q.day == 0
                   for q in sc.quota_changes):
            raise ValueError(f"region {region!r} needs a day-0 quota change")
    for rec in sc.ingest:
        if not (0 <= rec.day < sc.horizon_days):
            raise ValueError(f"ingest day {rec.day} outside horizon")
        if rec.region not in sc.regions:
            raise ValueError(f"ingest references unknown region {rec.region!r}")
    for m in sc.migrations:
        if m.src_region not in sc.regions or m.dst_region not in sc.regions:
            raise ValueError(f"migration {m.batch_id} references bad region")
        if m.duration_days <= 0:
            raise ValueError(f"migration {m.batch_id} needs positive duration")
    if sc.billing.cycle_days <= 0 or sc.billing.delay_days < 0:
        raise ValueError("billing cycle must be positive and delay non-negative")
