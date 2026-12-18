"""Integration checks for benchmark evidence in the L3 snapshot journal."""

from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import model
from snapshot import log
from snapshot import store as snapshots

from . import index, store
from .manager import record, retention
from .reader import MemoryReader
from .trials import ArchivedTrial, Trial, record_trial


def capture(second, *, host="a", boot=1):
    when = f"2026-12-01T00:00:{second:02d}Z"
    observer = {"host_id": host, "boot_id": f"00000000-0000-4000-8000-{boot:012d}"}
    key = "linux.cgroup.cpu.weight"
    row = model.observation(
        observer,
        key,
        {"scope": "cgroup", "instance_id": "redis", "locator": {}},
        {"reader": "cgroup", "locator": "/fixture/cpu.weight"},
        {"observed_at": when, "monotonic_ns": second},
        "100",
        None,
    )
    selection = model.Selection(
        mode="explicit",
        requested_ids=[key],
        resolved_ids={key: key},
        sources=["cgroup"],
        selectors={},
        discovered_ids=[key],
    )
    return model.context(
        observer, [row], [], {}, selection=selection, started_at=when, finished_at=when
    )


class TrialTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = {"root": root, "experiment": "grid"}
        self.reader = MemoryReader(root)
        self.trial = Trial(
            "t1", "R1", "latency", 1, {"rate": 100}, {"cpu.weight": "100"}, {"p99": 2.5}
        )

    def read(self):
        return self.reader.trials(experiment="grid", workloads=["R1"], objective="latency")

    def test_round_trip_filters_and_endpoint_provenance(self):
        first, last = capture(1), capture(2)
        pre, post = record_trial(first, last, self.trial, **self.store)
        for other in (
            replace(self.trial, trial_id="t2", workload="R2"),
            replace(self.trial, trial_id="t3", objective="throughput"),
        ):
            record_trial(first, last, other, **self.store)
        record_trial(first, last, self.trial, root=self.store["root"], experiment="other")
        store.sync(self.store["root"])
        with (
            patch.object(snapshots, "scan", side_effect=AssertionError("unexpected full scan")),
            patch.object(index, "read", wraps=index.read) as reads,
        ):
            self.assertEqual(self.read(), [ArchivedTrial(self.trial, pre, post)])
        self.assertCountEqual([c.args[1]["snapshot_id"] for c in reads.call_args_list], [pre, post])
        self.assertEqual(self.reader.get_snapshot(pre)["context"], first)
        self.assertEqual(self.reader.get_snapshot(post)["context"], last)

    def test_trial_filter_is_verified_against_the_snapshot(self):
        record_trial(capture(1), capture(2), replace(self.trial, workload="R2"), **self.store)
        with log.open_log(self.store["root"]) as journal:
            rows = list(index.rows(journal))
        rows[1]["trial"]["workload"] = "R1"
        with patch.object(index, "rows", return_value=rows), self.assertRaisesRegex(ValueError, "index"):
            self.read()

    def test_retention_keeps_the_referenced_start_across_segments(self):
        old = record_trial(capture(1), capture(2), replace(self.trial, trial_id="t0"), **self.store)
        with patch.object(log, "MAX_FRAMES", 1):
            pre, post = record_trial(capture(3), capture(4), self.trial, **self.store)
        policy = dict(self.store, before="2026-12-01T00:00:04Z", keep_last=0)
        plan = retention(**policy)
        self.assertCountEqual([r["snapshot_id"] for r in plan["candidates"]], old)
        reasons = {r["snapshot_id"]: r["reason"] for r in plan["retained"]}
        self.assertEqual(reasons, {pre: "trial_start", post: "within_retention"})
        self.assertEqual(retention(**policy, apply=True), dict(plan, applied=True))
        self.assertEqual(self.read(), [ArchivedTrial(self.trial, pre, post)])

    def test_protected_result_overrides_budget_and_full_expiry_removes_both(self):
        pre, post = record_trial(capture(1), capture(2), self.trial, **self.store)
        policy = dict(self.store, max_bytes=0, keep_last=0, apply=True)
        plan = retention(**policy, protect=[post])
        self.assertGreater(plan["retained_bytes"], 0)
        self.assertEqual(self.read(), [ArchivedTrial(self.trial, pre, post)])
        expired = retention(**policy)
        self.assertCountEqual([r["snapshot_id"] for r in expired["candidates"]], [pre, post])
        self.assertEqual(self.read(), [])

    def test_invalid_window_rejected_before_publication(self):
        for end in (capture(1), capture(2), capture(3, boot=2), capture(3, host="b")):
            with self.subTest(end=end["observer"]), self.assertRaises(ValueError):
                record_trial(capture(2), end, self.trial, **self.store)
        self.assertEqual(list(self.store["root"].iterdir()), [])

    def test_duplicate_trial_id_cannot_be_counted_twice(self):
        for start in (1, 3):
            record_trial(capture(start), capture(start + 1), self.trial, **self.store)
        with self.assertRaisesRegex(ValueError, "duplicate trial"):
            self.read()

    def post(self, before):
        info = {
            "edge": "post",
            "trial": "t1",
            "before": before,
            "result": asdict(self.trial),
        }
        record(capture(3), collection_info=info, **self.store)

    def test_missing_endpoint_never_replaced_by_adjacent_pre(self):
        record(capture(1), collection_info={"edge": "pre", "trial": "t1"}, **self.store)
        self.assertEqual(self.read(), [])
        self.post("missing")
        with self.assertRaisesRegex(ValueError, "endpoint"):
            retention(**self.store, max_bytes=0, apply=True)
        with self.assertRaisesRegex(ValueError, "endpoint"):
            self.read()

    def test_foreign_endpoint_rejected(self):
        pre, _ = record(capture(1), collection_info={"edge": "pre", "trial": "t2"}, **self.store)
        self.post(pre)
        with self.assertRaisesRegex(ValueError, "identity"):
            self.read()

    def test_invalid_trial_fields(self):
        for change in (
            {"trial_id": " "},
            {"block": -1},
            {"block": True},
            {"settings": {}},
            {"features": {"rate": float("inf")}},
            {"metrics": {"p99": float("nan")}},
            {"metrics": {"p99": True}},
            {"metrics": {"p99": "2.5"}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace(self.trial, **change)
