"""Input data structures for a retention-planning scenario."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Optional

TIERS = ("index", "hot", "archive")

# Cost-attribution labels (also used as overspend reasons).
COMP_BASE = "base"                  # ordinary single-copy data
COMP_MIGRATION_DUP = "migration_duplicate"  # second regional copy during migration
COMP_PROTECTED_CONTROL = "protected_control"  # unsampled control, undeletable
COMP_SAMPLE = "sample"              # persistent sample-directory object

COMPONENT_LABELS = {
    COMP_BASE: "常规副本",
    COMP_MIGRATION_DUP: "迁移双占副本",
    COMP_PROTECTED_CONTROL: "受保护对照记录",
    COMP_SAMPLE: "持久样本目录",
}


@dataclass
class TierRule:
    """Age boundaries (in days) between storage tiers."""

    index_days: int
    hot_days: int

    def tier_of(self, age: int) -> str:
        if age < self.index_days:
            return "index"
        if age < self.index_days + self.hot_days:
            return "hot"
        return "archive"


@dataclass
class Batch:
    batch_id: str
    region: str
    ingest_day: int
    size_gb: float
    control: bool = False
    sampled_day: Optional[int] = None


@dataclass
class Copy:
    """A region-resident copy of a batch (or a permanent sample object)."""

    batch_id: str
    region: str
    size_gb: float
    arrived_day: int
    permanent: bool = False


@dataclass
class IngestRecord:
    day: int
    region: str
    size_gb: float
    control: bool = False
    batch_id: Optional[str] = None


@dataclass
class Migration:
    batch_id: str
    src_region: str
    dst_region: str
    start_day: int
    duration_days: int  # both copies coexist for this many days


@dataclass
class QuotaChange:
    day: int
    region: str
    capacity_gb: float
    tier_budgets: dict[str, float]  # daily cost budget per tier


@dataclass
class SamplingRule:
    day: int
    region: str  # "*" matches every region
    max_age_days: int
    rate: float


@dataclass
class BillingRule:
    cycle_days: int
    delay_days: int
    correction: dict[str, float]  # actual/estimated multiplier per region
    fixed_fee: dict[str, float] = field(default_factory=dict)


@dataclass
class Scenario:
    name: str
    horizon_days: int
    start_date: date
    regions: list[str]
    tier_rule: TierRule
    retention_days: int
    pricing: dict[str, dict[str, float]]  # region -> tier -> price per GB-day
    ingest: list[IngestRecord]
    migrations: list[Migration]
    quota_changes: list[QuotaChange]
    sampling: list[SamplingRule]
    billing: BillingRule
    sample_fraction: float = 0.25
    seed: int = 42
