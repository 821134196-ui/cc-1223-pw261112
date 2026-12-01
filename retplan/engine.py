"""Daily simulation engine.

The same scenario is run under two enforcement strategies:

* ``per_region`` — each region has its own capacity cap and tier budgets;
  deletions are ranked within one region.
* ``global``      — caps/budgets are pooled across regions; deletions are
  ranked globally (migration duplicate copies first).

Control batches that have never been sampled are *protected*: neither expiry
nor quota pressure may delete their only copy. Sampling leaves a permanent
object in that region's persistent sample directory.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Optional

from .models import (
    COMP_BASE,
    COMP_MIGRATION_DUP,
    COMP_PROTECTED_CONTROL,
    COMP_SAMPLE,
    TIERS,
    Batch,
    Copy,
    Scenario,
)


# --------------------------------------------------------------------------- #
# Result containers
# --------------------------------------------------------------------------- #
@dataclass
class DeletionEvent:
    day: int
    batch_id: str
    region: str
    size_gb: float
    reason: str  # "expiry" | "capacity"
    component: str
    protected: bool  # True = the batch was protected and had to be retained


@dataclass
class OverspendEvent:
    day: int
    region: str  # "*" for global enforcement
    tier: str
    budget: float
    actual: float
    excess: float
    reason: str  # dominant component label
    detail: dict[str, float]


@dataclass
class TierUsage:
    stored_gb: float = 0.0
    cost: float = 0.0
    by_component_gb: dict[str, float] = field(default_factory=dict)
    by_component_cost: dict[str, float] = field(default_factory=dict)


@dataclass
class DayRecord:
    day: int
    date: str
    region_tier_usage: dict[str, dict[str, TierUsage]]
    region_capacity: dict[str, float]
    region_budgets: dict[str, dict[str, float]]
    total_cost: float
    deletions: list[DeletionEvent]
    overspends: list[OverspendEvent]
    capacity_breaches: list[dict]
    ingest_gb: float
    sampled_ids: list[str]


@dataclass
class LookbackReport:
    region: str
    earliest_day: Optional[int]
    latest_day: Optional[int]
    contiguous_from_day: Optional[int]
    intervals: list[tuple[int, int]]  # [(start_day, end_day), ...]
    covered_days: int
    missing_days: list[int]
    total_ingest_days: int


@dataclass
class SimResult:
    strategy: str
    horizon_days: int
    days: list[DayRecord]
    batches: dict[str, Batch]
    deletions: list[DeletionEvent]
    protected_control: list[dict]
    overspends: list[OverspendEvent]
    capacity_breaches: list[dict]
    lookback: list[LookbackReport]
    sample_directory: list[dict]
    migration_report: list[dict]
    totals: dict


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _effective_quota(changes, day: int, region: str):
    cap, budgets = None, None
    for ch in changes:
        if ch.region == region and ch.day <= day:
            cap, budgets = ch.capacity_gb, dict(ch.tier_budgets)
    return cap, budgets


def _new_usage():
    return {t: TierUsage() for t in TIERS}


def _is_protected(batch: Batch, day: int) -> bool:
    """A control batch is protected until it has been sampled."""
    return batch.control and batch.sampled_day is None


def _copy_component(batch: Batch, copy: Copy) -> str:
    if copy.permanent:
        return COMP_SAMPLE
    if _is_protected(batch, copy.arrived_day):
        return COMP_PROTECTED_CONTROL
    # Transient migration copies are ranked by the caller; base classification
    # here only feeds cost attribution.
    return COMP_BASE


class _Engine:
    def __init__(self, scenario: Scenario, strategy: str):
        self.s = scenario
        self.strategy = strategy
        self.batches: dict[str, Batch] = {}
        self.copies: dict[str, list[Copy]] = {}  # batch_id -> copies
        self.ingest_by_day: dict[int, list] = {}
        for rec in scenario.ingest:
            self.ingest_by_day.setdefault(rec.day, []).append(rec)
        self.days_out: list[DayRecord] = []
        self.all_deletions: list[DeletionEvent] = []
        self.all_overspends: list[OverspendEvent] = []
        self.all_breaches: list[dict] = []
        self.migration_seen: set[str] = set()

    # ------------------------------------------------------------------ #
    def run(self) -> SimResult:
        s = self.s
        for day in range(s.horizon_days):
            self._ingest(day)
            self._sample(day)
            self._migrate(day)
            deletions = self._expire(day)
            deletions += self._enforce_capacity(day)
            rec = self._account(day, deletions)
            self.days_out.append(rec)
        return self._build_result()

    # ------------------------------------------------------------------ #
    def _ingest(self, day: int):
        for idx, rec in enumerate(self.ingest_by_day.get(day, [])):
            bid = rec.batch_id or f"{rec.region}-d{day:03d}-{idx:02d}"
            if bid in self.batches:
                raise ValueError(f"duplicate batch id {bid}")
            self.batches[bid] = Batch(
                batch_id=bid,
                region=rec.region,
                ingest_day=day,
                size_gb=rec.size_gb,
                control=rec.control,
            )
            self.copies[bid] = [
                Copy(batch_id=bid, region=rec.region, size_gb=rec.size_gb,
                     arrived_day=day)
            ]

    # ------------------------------------------------------------------ #
    def _sample(self, day: int):
        s = self.s
        sampled = []
        for rule in s.sampling:
            if rule.day != day:
                continue
            for bid, batch in self.batches.items():
                if rule.region != "*" and batch.region != rule.region:
                    continue
                if batch.sampled_day is not None:
                    continue
                if day - batch.ingest_day > rule.max_age_days:
                    continue
                batch.sampled_day = day
                sample_size = max(1.0, batch.size_gb * s.sample_fraction)
                self.copies[bid].append(
                    Copy(batch_id=bid, region=batch.region,
                         size_gb=sample_size, arrived_day=day, permanent=True)
                )
                sampled.append(bid)
        return sampled

    # ------------------------------------------------------------------ #
    def _migrate(self, day: int):
        """Open and close migration windows (dual occupancy in between)."""
        s = self.s
        for m in s.migrations:
            if day == m.start_day:
                if m.batch_id not in self.copies:
                    continue
                self.migration_seen.add(m.batch_id)
                self.copies[m.batch_id].append(
                    Copy(batch_id=m.batch_id, region=m.dst_region,
                         size_gb=next(c.size_gb for c in self.copies[m.batch_id]
                                      if c.region == m.src_region
                                      and not c.permanent),
                         arrived_day=day)
                )
            elif day == m.start_day + m.duration_days:
                copies = self.copies.get(m.batch_id, [])
                dst = [c for c in copies if c.region == m.dst_region
                       and not c.permanent]
                src = [c for c in copies if c.region == m.src_region
                       and not c.permanent]
                if dst and src:
                    copies.remove(src[0])  # source leaves after the window
                    self.batches[m.batch_id].region = m.dst_region

    # ------------------------------------------------------------------ #
    def _expire(self, day: int):
        s = self.s
        events = []
        for bid, copies in list(self.copies.items()):
            batch = self.batches[bid]
            age = day - batch.ingest_day
            if age < s.retention_days:
                continue
            for copy in list(copies):
                if copy.permanent:
                    continue
                if _is_protected(batch, day):
                    # Expiry is blocked: unsampled control records must stay.
                    events.append(DeletionEvent(
                        day=day, batch_id=bid, region=copy.region,
                        size_gb=copy.size_gb, reason="expiry",
                        component=COMP_PROTECTED_CONTROL, protected=True))
                    continue
                copies.remove(copy)
                events.append(DeletionEvent(
                    day=day, batch_id=bid, region=copy.region,
                    size_gb=copy.size_gb, reason="expiry",
                    component=COMP_BASE, protected=False))
            if not copies:
                del self.copies[bid]
        self.all_deletions.extend(events)
        return events

    # ------------------------------------------------------------------ #
    def _candidates(self, region: Optional[str]):
        """Deletable (copy, batch) pairs, ranked best-to-delete first."""
        out = []
        for bid, copies in self.copies.items():
            batch = self.batches[bid]
            for copy in copies:
                if copy.permanent or _is_protected(batch, self._day):
                    continue
                if region is not None and copy.region != region:
                    continue
                transient = len(copies) > 1 and not copy.permanent
                # Duplicate migration copies first; within each class oldest
                # (largest age) first so the youngest queryable data survives.
                rank_key = (0 if transient else 1,
                            batch.ingest_day,
                            copy.arrived_day)
                out.append((rank_key, bid, copy))
        out.sort(key=lambda x: x[0])
        return [(bid, copy) for _, bid, copy in out]

    def _enforce_capacity(self, day: int):
        self._day = day
        s = self.s
        events = []
        if self.strategy == "per_region":
            for region in s.regions:
                cap, _ = _effective_quota(s.quota_changes, day, region)
                events += self._shrink(region, cap, day)
        else:
            caps = []
            for region in s.regions:
                cap, _ = _effective_quota(s.quota_changes, day, region)
                caps.append(cap)
            events += self._shrink(None, sum(caps), day)
            # A region may still be over its own physical cap even when the
            # global pool fits; record that as a breach (not force-deleted,
            # since global headroom exists elsewhere).
        events += self._record_breaches(day)
        self.all_deletions.extend(events)
        return events

    def _stored(self, region: Optional[str]) -> float:
        total = 0.0
        for bid, copies in self.copies.items():
            for copy in copies:
                if region is None or copy.region == region:
                    total += copy.size_gb
        return total

    def _shrink(self, region: Optional[str], cap: Optional[float], day: int):
        events = []
        if cap is None:
            return events
        for bid, copy in self._candidates(region):
            if self._stored(region) <= cap:
                break
            still_dual = any(c.region != copy.region
                             for c in self.copies[bid])
            self.copies[bid].remove(copy)
            events.append(DeletionEvent(
                day=day, batch_id=bid, region=copy.region,
                size_gb=copy.size_gb, reason="capacity",
                component=COMP_MIGRATION_DUP if still_dual else COMP_BASE,
                protected=False))
            if not self.copies[bid]:
                del self.copies[bid]
        if self._stored(region) > cap + 1e-9:
            self.all_breaches.append({
                "day": day,
                "region": region or "*GLOBAL*",
                "cap_gb": cap,
                "stored_gb": round(self._stored(region), 2),
                "excess_gb": round(self._stored(region) - cap, 2),
                "blocked_by": "protected control records / sample directory",
            })
        return events

    def _record_breaches(self, day: int):
        """Per-region physical cap breaches under global enforcement."""
        if self.strategy != "global":
            return []
        s = self.s
        for region in s.regions:
            cap, _ = _effective_quota(s.quota_changes, day, region)
            if cap is None:
                continue
            stored = self._stored(region)
            if stored > cap + 1e-9:
                self.all_breaches.append({
                    "day": day,
                    "region": region,
                    "cap_gb": cap,
                    "stored_gb": round(stored, 2),
                    "excess_gb": round(stored - cap, 2),
                    "blocked_by": "global strategy retains headroom elsewhere",
                })
        return []

    # ------------------------------------------------------------------ #
    def _account(self, day: int, deletions):
        s = self.s
        usage = {r: _new_usage() for r in s.regions}
        ingest_today = 0.0
        for rec in self.ingest_by_day.get(day, []):
            ingest_today += rec.size_gb

        sampled_ids = [
            bid for bid, b in self.batches.items() if b.sampled_day == day
        ]

        for bid, copies in self.copies.items():
            batch = self.batches[bid]
            for copy in copies:
                age = day - batch.ingest_day
                tier = s.tier_rule.tier_of(age)
                component = self._component_of(batch, copy)
                price = s.pricing[copy.region][tier]
                cost = copy.size_gb * price
                u = usage[copy.region][tier]
                u.stored_gb += copy.size_gb
                u.cost += cost
                u.by_component_gb[component] = (
                    u.by_component_gb.get(component, 0.0) + copy.size_gb)
                u.by_component_cost[component] = (
                    u.by_component_cost.get(component, 0.0) + cost)

        region_capacity, region_budgets = {}, {}
        total_cost = 0.0
        for region in s.regions:
            cap, budgets = _effective_quota(s.quota_changes, day, region)
            region_capacity[region] = cap if cap is not None else float("inf")
            region_budgets[region] = budgets or {}
            for tier in TIERS:
                total_cost += usage[region][tier].cost

        overspends = self._check_budgets(day, usage, region_budgets)
        self.all_overspends.extend(overspends)

        return DayRecord(
            day=day,
            date=(s.start_date + timedelta(days=day)).isoformat(),
            region_tier_usage=usage,
            region_capacity=region_capacity,
            region_budgets=region_budgets,
            total_cost=round(total_cost, 4),
            deletions=deletions,
            overspends=overspends,
            capacity_breaches=[b for b in self.all_breaches
                               if b["day"] == day],
            ingest_gb=round(ingest_today, 2),
            sampled_ids=sampled_ids,
        )

    def _component_of(self, batch: Batch, copy: Copy) -> str:
        if copy.permanent:
            return COMP_SAMPLE
        if _is_protected(batch, copy.arrived_day):
            return COMP_PROTECTED_CONTROL
        if len(self.copies[batch.batch_id]) > 1:
            return COMP_MIGRATION_DUP
        return COMP_BASE

    def _check_budgets(self, day, usage, region_budgets):
        events = []
        s = self.s
        if self.strategy == "per_region":
            for region in s.regions:
                budgets = region_budgets.get(region, {})
                for tier in TIERS:
                    actual = usage[region][tier].cost
                    budget = budgets.get(tier)
                    if budget is not None and actual > budget + 1e-9:
                        comp = usage[region][tier].by_component_cost
                        reason = max(comp, key=comp.get) if comp else COMP_BASE
                        events.append(OverspendEvent(
                            day=day, region=region, tier=tier,
                            budget=round(budget, 2), actual=round(actual, 2),
                            excess=round(actual - budget, 2), reason=reason,
                            detail={k: round(v, 2)
                                    for k, v in comp.items()}))
        else:
            for tier in TIERS:
                actual = sum(usage[r][tier].cost for r in s.regions)
                budget = sum(region_budgets.get(r, {}).get(tier, 0.0)
                             for r in s.regions)
                if budget > 0 and actual > budget + 1e-9:
                    comp = {}
                    for r in s.regions:
                        for k, v in usage[r][tier].by_component_cost.items():
                            comp[k] = comp.get(k, 0.0) + v
                    reason = max(comp, key=comp.get) if comp else COMP_BASE
                    events.append(OverspendEvent(
                        day=day, region="*", tier=tier,
                        budget=round(budget, 2), actual=round(actual, 2),
                        excess=round(actual - budget, 2), reason=reason,
                        detail={k: round(v, 2) for k, v in comp.items()}))
        return events

    # ------------------------------------------------------------------ #
    def _build_result(self) -> SimResult:
        s = self.s
        protected = []
        for bid, batch in self.batches.items():
            if batch.control:
                protected.append({
                    "batch_id": bid,
                    "region": batch.region,
                    "ingest_day": batch.ingest_day,
                    "sampled_day": batch.sampled_day,
                    "protected_until": (batch.sampled_day
                                        if batch.sampled_day is not None
                                        else "end-of-horizon"),
                    "retained_gb": (batch.size_gb
                                    if batch.sampled_day is None else 0.0),
                    "alive": bid in self.copies,
                })

        sample_dir = []
        for bid, copies in self.copies.items():
            for copy in copies:
                if copy.permanent:
                    sample_dir.append({
                        "batch_id": bid,
                        "region": copy.region,
                        "sample_gb": round(copy.size_gb, 2),
                        "created_day": copy.arrived_day,
                        "origin_ingest_day": self.batches[bid].ingest_day,
                    })

        migration_report = []
        for m in s.migrations:
            batch = self.batches.get(m.batch_id)
            live = self.copies.get(m.batch_id, [])
            window_end = m.start_day + m.duration_days
            if batch is not None and batch.region == m.dst_region:
                status = "completed"
            elif window_end < s.horizon_days:
                status = "aborted"  # source died before/within the window
            else:
                status = "in_progress"
            migration_report.append({
                "batch_id": m.batch_id,
                "src": m.src_region,
                "dst": m.dst_region,
                "window": [m.start_day, window_end],
                "dual_occupancy_gb_days": round(
                    (batch.size_gb if batch else 0.0)
                    * m.duration_days, 2),
                "final_regions": sorted({c.region for c in live}),
                "status": status,
            })

        lookback = [self._lookback(r) for r in s.regions]
        totals = self._totals()
        return SimResult(
            strategy=self.strategy,
            horizon_days=s.horizon_days,
            days=self.days_out,
            batches=self.batches,
            deletions=self.all_deletions,
            protected_control=protected,
            overspends=self.all_overspends,
            capacity_breaches=self.all_breaches,
            lookback=lookback,
            sample_directory=sample_dir,
            migration_report=migration_report,
            totals=totals,
        )

    def _lookback(self, region: str) -> LookbackReport:
        ingest_days = self._ingest_days(region)
        alive_days = set()
        for bid, copies in self.copies.items():
            batch = self.batches[bid]
            if batch.control:
                continue
            if any(c.region == region and not c.permanent for c in copies):
                alive_days.add(batch.ingest_day)
        present = [d for d in ingest_days if d in alive_days]
        intervals = []
        if present:
            start = prev = present[0]
            for d in present[1:]:
                if d == prev + 1:
                    prev = d
                else:
                    intervals.append((start, prev))
                    start = prev = d
            intervals.append((start, prev))
        # Contiguous queryable window ending at the latest data.
        contiguous_from = None
        if present:
            contiguous_from = present[-1]
            i = len(present) - 1
            while i > 0 and present[i] - present[i - 1] == 1:
                contiguous_from = present[i - 1]
                i -= 1
        missing = sorted(set(ingest_days) - alive_days)
        return LookbackReport(
            region=region,
            earliest_day=present[0] if present else None,
            latest_day=present[-1] if present else None,
            contiguous_from_day=contiguous_from,
            intervals=intervals,
            covered_days=len(present),
            missing_days=missing,
            total_ingest_days=len(ingest_days),
        )

    def _ingest_days(self, region: str):
        return sorted({
            rec.day for rec in self.s.ingest if rec.region == region
        })

    def _totals(self):
        s = self.s
        total_cost = sum(d.total_cost for d in self.days_out)
        capacity_deleted = sum(d.size_gb for d in self.all_deletions
                               if d.reason == "capacity" and not d.protected)
        expiry_deleted = sum(d.size_gb for d in self.all_deletions
                             if d.reason == "expiry" and not d.protected)
        blocked = sum(d.size_gb for d in self.all_deletions
                      if d.protected)
        tier_cost = {t: 0.0 for t in TIERS}
        region_cost = {r: 0.0 for r in s.regions}
        component_cost = {}
        for d in self.days_out:
            for r in s.regions:
                for t in TIERS:
                    u = d.region_tier_usage[r][t]
                    tier_cost[t] += u.cost
                    region_cost[r] += u.cost
                    for k, v in u.by_component_cost.items():
                        component_cost[k] = component_cost.get(k, 0.0) + v
        return {
            "total_estimated_cost": round(total_cost, 2),
            "tier_cost": {k: round(v, 2) for k, v in tier_cost.items()},
            "region_cost": {k: round(v, 2) for k, v in region_cost.items()},
            "component_cost": {k: round(v, 2)
                               for k, v in component_cost.items()},
            "capacity_deleted_gb": round(capacity_deleted, 2),
            "expiry_deleted_gb": round(expiry_deleted, 2),
            "protected_retention_gb_days": round(blocked, 2),
            "overspend_days": len({(o.day, o.region, o.tier)
                                   for o in self.all_overspends}),
            "total_excess_cost": round(
                sum(o.excess for o in self.all_overspends), 2),
            "breach_days": len({b["day"] for b in self.all_breaches}),
        }


def run_simulation(scenario: Scenario, strategy: str) -> SimResult:
    if strategy not in ("per_region", "global"):
        raise ValueError(f"unknown strategy {strategy!r}")
    return _Engine(scenario, strategy).run()
