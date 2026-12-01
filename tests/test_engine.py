"""Unit tests for the retention-planning engine."""
import os
import tempfile
import unittest
from datetime import date

from retplan.billing import reconcile
from retplan.engine import run_simulation
from retplan.models import (
    BillingRule,
    IngestRecord,
    Migration,
    QuotaChange,
    SamplingRule,
    Scenario,
    TierRule,
)
from retplan.scenario import build_demo, load_scenario, _from_dict


def base_scenario(**overrides):
    sc = Scenario(
        name="unit",
        horizon_days=60,
        start_date=date(2026, 1, 1),
        regions=["r1", "r2"],
        tier_rule=TierRule(index_days=2, hot_days=5),
        retention_days=20,
        pricing={
            "r1": {"index": 0.1, "hot": 0.05, "archive": 0.01},
            "r2": {"index": 0.1, "hot": 0.05, "archive": 0.01},
        },
        ingest=[IngestRecord(day=d, region="r1", size_gb=100.0)
                for d in range(60)],
        migrations=[],
        quota_changes=[
            QuotaChange(0, "r1", 100000.0,
                        {"index": 999, "hot": 999, "archive": 999}),
            QuotaChange(0, "r2", 100000.0,
                        {"index": 999, "hot": 999, "archive": 999}),
        ],
        sampling=[],
        billing=BillingRule(cycle_days=30, delay_days=5,
                            correction={"r1": 1.1, "r2": 1.0},
                            fixed_fee={"r1": 2.0}),
    )
    for k, v in overrides.items():
        setattr(sc, k, v)
    return sc


class TieringTests(unittest.TestCase):
    def test_tier_boundaries(self):
        rule = TierRule(index_days=2, hot_days=5)
        self.assertEqual(rule.tier_of(0), "index")
        self.assertEqual(rule.tier_of(1), "index")
        self.assertEqual(rule.tier_of(2), "hot")
        self.assertEqual(rule.tier_of(6), "hot")
        self.assertEqual(rule.tier_of(7), "archive")


class ControlProtectionTests(unittest.TestCase):
    def _scenario(self):
        ingest = [IngestRecord(day=0, region="r1", size_gb=500.0,
                               control=True, batch_id="c1")]
        return base_scenario(ingest=ingest, retention_days=10)

    def test_unsampled_control_never_deleted(self):
        sc = self._scenario()  # no sampling rules at all
        for strategy in ("per_region", "global"):
            res = run_simulation(sc, strategy)
            self.assertIn("c1", res.batches)
            # Expiry attempted every day from retention onward, all blocked.
            blocked = [e for e in res.deletions if e.protected]
            self.assertGreater(len(blocked), 0)
            self.assertTrue(all(e.batch_id == "c1" for e in blocked))
            # No hard deletion of the control ever happened.
            self.assertFalse(any(
                e.batch_id == "c1" and not e.protected
                for e in res.deletions))
            ledger = next(c for c in res.protected_control
                          if c["batch_id"] == "c1")
            self.assertIsNone(ledger["sampled_day"])
            self.assertTrue(ledger["alive"])

    def test_control_deletable_after_sampling_but_sample_remains(self):
        sc = self._scenario()
        sc.sampling = [SamplingRule(day=5, region="r1",
                                    max_age_days=10, rate=1.0)]
        res = run_simulation(sc, "per_region")
        # Original copy may expire at day 10, but a permanent sample exists.
        samples = [s for s in res.sample_directory
                   if s["batch_id"] == "c1"]
        self.assertEqual(len(samples), 1)
        ledger = next(c for c in res.protected_control
                      if c["batch_id"] == "c1")
        self.assertEqual(ledger["sampled_day"], 5)
        # No blocked events: it was sampled before retention.
        self.assertFalse(any(e.protected for e in res.deletions))

    def test_capacity_pressure_cannot_remove_protected_control(self):
        ingest = [IngestRecord(day=0, region="r1", size_gb=500.0,
                               control=True, batch_id="c1"),
                  IngestRecord(day=1, region="r1", size_gb=500.0)]
        sc = base_scenario(
            ingest=ingest, retention_days=99,
            quota_changes=[
                QuotaChange(0, "r1", 100.0,
                            {"index": 999, "hot": 999, "archive": 999}),
                QuotaChange(0, "r2", 100000.0,
                            {"index": 999, "hot": 999, "archive": 999}),
            ])
        res = run_simulation(sc, "per_region")
        ledger = next(c for c in res.protected_control
                      if c["batch_id"] == "c1")
        self.assertTrue(ledger["alive"])
        # The control alone (500 GB) exceeds the 100 GB cap → breach recorded.
        self.assertTrue(any(b["region"] == "r1"
                            for b in res.capacity_breaches))


class MigrationTests(unittest.TestCase):
    def test_dual_occupancy_then_source_leaves(self):
        sc = base_scenario(migrations=[
            Migration(batch_id="r1-d005-00", src_region="r1",
                      dst_region="r2", start_day=10, duration_days=4)
        ])
        res = run_simulation(sc, "per_region")
        # On days 10..13 two non-permanent copies coexist.
        for day in (10, 11, 12, 13):
            rec = res.days[day]
            r2 = sum(rec.region_tier_usage["r2"][t].stored_gb
                     for t in ("index", "hot", "archive"))
            self.assertGreater(r2, 0.0)
        mig = next(m for m in res.migration_report
                   if m["batch_id"] == "r1-d005-00")
        self.assertEqual(mig["status"], "completed")
        self.assertEqual(mig["dual_occupancy_gb_days"], 400.0)

    def test_migration_aborts_when_source_deleted_first(self):
        # Tight cap in r1 deletes the batch before the window opens.
        sc = base_scenario(
            migrations=[Migration(batch_id="r1-d005-00", src_region="r1",
                                  dst_region="r2", start_day=30,
                                  duration_days=4)],
            quota_changes=[
                QuotaChange(0, "r1", 1.0,
                            {"index": 999, "hot": 999, "archive": 999}),
                QuotaChange(0, "r2", 100000.0,
                            {"index": 999, "hot": 999, "archive": 999}),
            ])
        res = run_simulation(sc, "per_region")
        mig = next(m for m in res.migration_report
                   if m["batch_id"] == "r1-d005-00")
        self.assertEqual(mig["status"], "aborted")
        self.assertEqual(mig["final_regions"], [])


class StrategyTests(unittest.TestCase):
    def test_global_pools_budgets_and_caps(self):
        # r1 over its own budget but pooled total fits → global has fewer
        # overspend events than per_region.
        sc = base_scenario(quota_changes=[
            QuotaChange(0, "r1", 100000.0,
                        {"index": 0.01, "hot": 999, "archive": 999}),
            QuotaChange(0, "r2", 100000.0,
                        {"index": 999, "hot": 999, "archive": 999}),
        ])
        pr = run_simulation(sc, "per_region")
        gl = run_simulation(sc, "global")
        self.assertGreater(pr.totals["overspend_days"],
                           gl.totals["overspend_days"])

    def test_capacity_breach_under_global_is_recorded_not_forced(self):
        sc = base_scenario(quota_changes=[
            QuotaChange(0, "r1", 1.0,
                        {"index": 999, "hot": 999, "archive": 999}),
            QuotaChange(0, "r2", 100000.0,
                        {"index": 999, "hot": 999, "archive": 999}),
        ])
        res = run_simulation(sc, "global")
        # Global pool has room, so data is retained; r1's physical breach is
        # still surfaced.
        self.assertTrue(any(b["region"] == "r1"
                            for b in res.capacity_breaches))


class BillingTests(unittest.TestCase):
    def test_reconciliation_math_and_pending_bills(self):
        sc = base_scenario()
        res = run_simulation(sc, "per_region")
        rec = reconcile(sc, res)
        # 60 days / 30-day cycles = 2 bills per region; delay 5 means the
        # second bill (arrival day 65) is still pending at horizon 60.
        self.assertEqual(rec["settled_bills"], 2)
        self.assertEqual(rec["pending_bills"], 2)
        row = next(r for r in rec["rows"]
                   if r.region == "r1" and r.bill_id.startswith("C00"))
        # actual = estimated * 1.1 + 2.0
        self.assertAlmostEqual(
            row.actual, round(row.estimated * 1.1 + 2.0, 2), places=1)
        self.assertGreater(rec["abs_error_pct"], 0.0)


class DemoScenarioTests(unittest.TestCase):
    def test_demo_end_to_end_invariants(self):
        sc = build_demo()
        for strategy in ("per_region", "global"):
            res = run_simulation(sc, strategy)
            ledger = {c["batch_id"]: c for c in res.protected_control}
            # No unsampled control copy is ever hard-deleted.
            for e in res.deletions:
                if e.protected:
                    continue
                if e.batch_id in ledger:
                    self.assertIsNotNone(
                        ledger[e.batch_id]["sampled_day"],
                        f"{e.batch_id} deleted before sampling")
            # Unsampled controls must all be retained at horizon.
            for c in res.protected_control:
                if c["sampled_day"] is None:
                    self.assertTrue(c["alive"])
            # Permanent samples are never deleted: no deletion event may
            # carry the sample component.
            from retplan.models import COMP_SAMPLE
            self.assertFalse(any(e.component == COMP_SAMPLE
                                 for e in res.deletions))
            # Lookback reports are internally consistent.
            for lb in res.lookback:
                self.assertEqual(lb.covered_days + len(lb.missing_days),
                                 lb.total_ingest_days)
                self.assertEqual(lb.covered_days,
                                 sum(hi - lo + 1
                                     for lo, hi in lb.intervals))

    def test_json_roundtrip(self):
        sc = build_demo()
        from retplan.cli import main
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "demo.json")
            main(["dump-demo", "--out", path])
            loaded = load_scenario(path)
            self.assertEqual(loaded.horizon_days, sc.horizon_days)
            self.assertEqual(len(loaded.ingest), len(sc.ingest))
            res1 = run_simulation(sc, "per_region")
            res2 = run_simulation(loaded, "per_region")
            self.assertEqual(res1.totals, res2.totals)

    def test_invalid_scenario_rejected(self):
        raw = {"name": "bad", "horizon_days": 10,
               "start_date": "2026-01-01", "regions": ["x"],
               "tier_rule": {"index_days": 1, "hot_days": 2},
               "retention_days": 5, "pricing": {},
               "ingest": [], "quota_changes": [],
               "billing": {"cycle_days": 30, "delay_days": 5,
                           "correction": {}}}
        with self.assertRaises(ValueError):
            _from_dict(raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
