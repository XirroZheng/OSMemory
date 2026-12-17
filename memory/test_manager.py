"""Joint snapshot publication, version history and retention invariants."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from collection import read
import model
from snapshot import log, store as snapshots
from .retention import delete_experiment
from . import index
from . import manager, store


class ManagerTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.key = "linux.cgroup.cpu.max"

    def capture(self, second, quota=200000, *, host="a", boot=None, experiment="test", denied=False,
                instance=None, skip_key=None, observed_at=None):
        when = f"2026-12-01T00:00:{second:02d}Z"
        observer = {"host_id": host, "boot_id": boot or "00000000-0000-4000-8000-000000000001"}
        row = {"target": dict(observer, scope="cgroup", instance_id=instance or "example-cgroup-a", locator={}),
               "parameter_id": self.key, "observed_at": observed_at or when, "monotonic_ns": second,
               "source": {"reader":"cgroup", "locator":"/fixture/cpu.max"}}
        if denied:
            row.update(status="read_error", error="fixture denied")
        else:
            row.update(status="ok", value=f"{quota} 100000")
        key = skip_key or self.key
        skipped = [{"parameter_id": key, "scope": "cgroup", "reason": "missing fixture",
                    "instance_id": row["target"]["instance_id"]}] if skip_key else []
        selection = model.Selection(mode="explicit", requested_ids=[key], resolved_ids={key: key},
                                    sources=["cgroup"], selectors={}, discovered_ids=[] if skipped else [key])
        batch = model.context(observer, [] if skipped else [row], skipped, {}, selection=selection,
                              started_at=when, finished_at=when)
        return snapshots.save(batch, store=self.root, experiment=experiment)[0]

    def test_context_at_preserves_gaps_failures_and_evidence(self):
        first = self.capture(1)
        denied = self.capture(2, denied=True)
        skipped = self.capture(3, skip_key=self.key)
        sparse = self.capture(4, skip_key="linux.cgroup.cpu.weight")
        unfinished = self.capture(5, quota=300000, observed_at="2026-12-01T00:00:03Z")
        other_host = self.capture(3, host="b")
        other_experiment = self.capture(3, experiment="other")
        args = dict(experiment="test", host_id="a", scope="cgroup", instance_id="example-cgroup-a")
        result = manager.context_at(self.root, [self.key, "linux.cgroup.cpu.stat"], at="2026-12-01T08:00:04+08:00", **args)
        self.assertEqual(result["anchor"]["snapshot_id"], sparse)
        field = result["fields"][self.key]
        self.assertEqual(field["coverage_at_anchor"], "not_requested")
        self.assertEqual(field["latest_attempt"]["status"], "skipped")
        self.assertEqual(field["latest_attempt"]["provenance"]["field"], "skipped")
        self.assertNotIn("target", field["latest_attempt"])
        self.assertEqual(field["latest_failure_since_success"]["snapshot_id"], denied)
        self.assertEqual(field["last_success"]["age_seconds"], 3)
        self.assertEqual(field["last_success"]["provenance"], {"snapshot_id": first, "line": 1})
        self.assertIsNone(result["fields"]["linux.cgroup.cpu.stat"]["last_success"])
        before = manager.context_at(self.root, self.key, at="2026-12-01T00:00:00Z", **args)
        self.assertIsNone(before["anchor"])
        self.assertEqual(before["fields"][self.key]["coverage_at_anchor"], "no_snapshot")

    def test_disappearing_table_field_preserves_coverage(self):
        from collection.providers import linux

        key = "os.meminfo.Fixture"
        def capture():
            return manager.record(read(key, sources=("procfs",)), root=self.root, experiment="test")

        with patch.object(linux, "text", side_effect=["Fixture: 5 kB\n", "Other: 1 kB\n"]):
            first, _ = capture()
            _, last = capture()
        result = manager.context_at(self.root, key, experiment="test", host_id=last["observer"]["host_id"],
                                    scope="system", instance_id="system", at=last["finished_at"])
        field = result["fields"][key]
        self.assertEqual(field["coverage_at_anchor"], "skipped")
        self.assertEqual(field["latest_attempt"]["status"], "skipped")
        self.assertEqual(field["last_success"]["snapshot_id"], first)
        self.assertEqual(field["last_success"]["observation"]["value"], 5)
        self.assertEqual([r["status"] for r in store.history(self.root, key, scope="system")], ["ok", "skipped"])

    def test_context_at_stays_within_target_and_boot(self):
        first = self.capture(1)
        replaced = self.capture(2, instance="replacement", denied=True)
        reboot = self.capture(3, boot="00000000-0000-4000-8000-000000000002", skip_key=self.key)
        args = dict(experiment="test", host_id="a", scope="cgroup")
        def field(instance, second):
            return manager.context_at(self.root, self.key, instance_id=instance,
                                      at=f"2026-12-01T00:00:{second:02d}Z", **args)["fields"][self.key]
        self.assertEqual(field("example-cgroup-a", 1)["coverage_at_anchor"], "ok")
        self.assertEqual(field("example-cgroup-a", 2)["coverage_at_anchor"], "other_instance")
        self.assertIsNone(field("replacement", 2)["last_success"])
        self.assertIsNone(field("example-cgroup-a", 3)["last_success"])
        self.assertEqual(field("example-cgroup-a", 3)["latest_attempt"]["status"], "skipped")

    def test_context_at_selects_anchor_within_requested_boot(self):
        boot = "00000000-0000-4000-8000-000000000001"
        old = self.capture(1, boot=boot)
        new = self.capture(2, boot="00000000-0000-4000-8000-000000000002")
        args = dict(experiment="test", host_id="a", scope="cgroup", instance_id="example-cgroup-a",
                    at="2026-12-01T00:00:02Z")
        self.assertEqual(manager.context_at(self.root, self.key, **args)["anchor"]["snapshot_id"], new)
        selected = manager.context_at(self.root, self.key, **args, boot_id=boot)
        self.assertEqual(selected["anchor"]["snapshot_id"], old)
        self.assertEqual(selected["fields"][self.key]["last_success"]["age_seconds"], 1)
        with self.assertRaisesRegex(ValueError, "snapshot unavailable"):
            manager.context_at(self.root, self.key, **args, boot_id=boot, anchor_id=new)

    def test_no_history_outside_target_or_before_first_sample(self):
        path = self.capture(1)
        self.assertFalse(store.history(self.root, self.key, instance_id="other"))
        self.assertFalse(store.history(self.root, self.key, until="2026-12-01T00:00:01Z"))
        self.assertEqual(store.history(self.root, self.key, since="2026-12-01T00:00:01Z")[0]["observation"]["value"], "200000 100000")

    def test_stream_order_and_observed_changes(self):
        new = self.capture(2, quota=300000)
        old = self.capture(1)
        failed = self.capture(3, denied=True)
        reboot = self.capture(4, boot="00000000-0000-4000-8000-000000000002")
        other = self.capture(1, host="b")
        self.assertEqual([v["snapshot_id"] for v in manager.versions(self.root, "test", "a")],
                         [old, new, failed, reboot])
        self.assertEqual(manager.versions(self.root, "test", "a", at="2026-12-01T00:00:02Z")["snapshot_id"], new)
        self.assertIsNone(manager.versions(self.root, "test", "a", at="2026-12-01T00:00:00Z"))
        self.assertEqual(manager.changes(self.root, old, new, self.key)["items"][0]["result"], "changed")
        self.assertEqual(manager.changes(self.root, new, failed, self.key)["items"][0]["result"],
                         "reading_unavailable")
        self.assertEqual({x["result"] for x in manager.changes(self.root,old,reboot,self.key)["items"]},
                         {"no_matching_observation"})
        self.assertFalse(manager.changes(self.root,old,new,"linux.cgroup.memory.current")["before_coverage"]["requested"])

    def test_retention_deduplicates_and_recovers(self):
        old, latest = self.capture(1), self.capture(2)
        other = self.capture(1, host="b")
        keep = self.capture(1, experiment="outside")
        def ids():
            return {s["snapshot_id"] for s in store.list_snapshots(self.root)}
        cutoff = "2026-12-02T00:00:00Z"
        preview = manager.retention(self.root, "test", cutoff)
        self.assertEqual([c["snapshot_id"] for c in preview["candidates"]], [old])
        self.assertEqual(ids(), {old, latest, other, keep})
        with patch.object(Path, "unlink", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            manager.retention(self.root, "test", cutoff, apply=True)
        self.assertEqual(ids(), {latest, other, keep})
        self.assertEqual(len(list((self.root / "segments").glob("*.seg"))), 4)
        store.sync(self.root)
        self.assertEqual(len(list((self.root / "segments").glob("*.seg"))), 3)
        manager.retention(self.root, "test", cutoff, keep_last=0, apply=True)
        self.assertEqual(ids(), {keep})
        self.assertEqual(store.get_snapshot(self.root, keep)["context"]["records"][0]["parameter_id"], self.key)
        self.assertEqual(store.rebuild(self.root)["inserted"], 1)
        delete_experiment(self.root, "outside")
        self.assertEqual(ids(), set())

    def test_preview_includes_unindexed_and_protects_cutoff(self):
        first = self.capture(1)
        boundary = self.capture(2)
        policy = manager.retention(self.root,"test","2026-12-01T00:00:02Z",keep_last=0)
        self.assertFalse(list((self.root / "segments").glob("*.idx")))
        self.assertEqual([r["snapshot_id"] for r in policy["candidates"]],[first])
        self.assertEqual([r["snapshot_id"] for r in policy["retained"]],[boundary])

    def test_retention_preserves_observations_crossing_the_cutoff(self):
        old = self.capture(0)
        late = self.capture(1, quota=500000, observed_at="2026-12-01T00:00:05Z")
        self.capture(2)
        self.capture(6, skip_key="linux.cgroup.cpu.weight")
        cutoff = "2026-12-01T00:00:03Z"
        target = dict(experiment="test", host_id="a", scope="cgroup", instance_id="example-cgroup-a")

        def evidence():
            return [manager.context_at(self.root, self.key, at=f"2026-12-01T00:00:0{i}Z", **target)
                    for i in (3, 5, 6)]

        expected = evidence()
        self.assertEqual(expected[-1]["fields"][self.key]["last_success"]["snapshot_id"], late)
        plan = manager.retention(self.root, "test", cutoff, apply=True)
        self.assertEqual([r["snapshot_id"] for r in plan["candidates"]], [old])
        self.assertEqual(evidence(), expected)
        strict = manager.retention(self.root, "test", cutoff, keep_last=0)
        self.assertIn(late, {r["snapshot_id"] for r in strict["candidates"]})

    def test_retention_keeps_separate_baselines_for_overlapping_boots(self):
        # Clock adjustments may interleave completion times from different boots.
        earlier = self.capture(1, quota=100000)
        late = self.capture(2, observed_at="2026-12-01T00:00:05Z",
                            boot="00000000-0000-4000-8000-000000000002")
        self.capture(3, boot="00000000-0000-4000-8000-000000000003")
        self.capture(6, skip_key="linux.cgroup.cpu.weight")
        cutoff = "2026-12-01T00:00:04Z"
        target = dict(experiment="test", host_id="a", scope="cgroup", instance_id="example-cgroup-a")
        manager.retention(self.root, "test", cutoff, apply=True)
        rows = store.history(self.root, self.key, since=cutoff, **target)
        self.assertEqual([r["snapshot_id"] for r in rows], [late])
        result = manager.context_at(self.root, self.key, at="2026-12-01T00:00:06Z", **target)
        self.assertEqual(result["fields"][self.key]["last_success"]["snapshot_id"], earlier)

    def test_retention_preserves_first_anchor_tied_at_cutoff(self):
        prior = self.capture(1)
        with patch.object(snapshots, "uuid4", side_effect=["00000000-0000-4000-8000-000000000001",
                                                          "00000000-0000-4000-8000-000000000002"]):
            anchor = self.capture(2, skip_key="linux.cgroup.cpu.weight")
            self.capture(2, quota=450000)
        cutoff = "2026-12-01T00:00:02Z"
        manager.retention(self.root, "test", cutoff, apply=True)
        result = manager.context_at(self.root, self.key, at=cutoff, anchor_id=anchor, experiment="test",
                                    host_id="a", scope="cgroup", instance_id="example-cgroup-a")
        self.assertEqual(result["fields"][self.key]["last_success"]["snapshot_id"], prior)

    def test_comparison_reads_only_indexed_ranges(self):
        old, new = self.capture(1), self.capture(2, quota=300000)
        store.sync(self.root)
        with patch.object(snapshots, "scan", side_effect=AssertionError("reopened archive")):
            result = manager.changes(self.root, old, new, self.key)
        self.assertEqual(result["items"], snapshots.compare(old, new, store=self.root)["items"])

    def test_retention_rejects_changed_protected_archive(self):
        old, keep = self.capture(1), self.capture(2)
        store.sync(self.root)
        path = next((self.root / "segments").glob("*.seg"))
        data = bytearray(path.read_bytes())
        data[-log.TRAILER.size - 1] ^= 1
        path.write_bytes(data)
        with self.assertRaisesRegex(ValueError, "checksum"):
            manager.retention(self.root, "test", "2026-12-02T00:00:00Z", apply=True)
        self.assertTrue(path.exists())
        self.assertEqual(store.get_snapshot(self.root, old)["manifest"]["snapshot_id"], old)

    def test_recover_corrupt_index(self):
        sid = self.capture(1)
        store.sync(self.root)
        path = next((self.root / "segments").glob("*.idx"))
        path.write_bytes(b"broken")
        self.assertEqual(store.history(self.root, self.key)[0]["snapshot_id"], sid)
        self.assertEqual(path.read_bytes(), b"broken")
        self.assertEqual(store.sync(self.root)["inserted"], 1)
        self.assertEqual(store.sync(self.root)["already_indexed"], 1)

    def test_recovery_without_recapture(self):
        old = self.capture(1)
        store.sync(self.root)
        before = store.history(self.root, self.key)[0]
        ctx = store.get_snapshot(self.root, old)["context"]
        with patch.object(index, "BLOCK", 2), patch.object(index, "materialize", side_effect=OSError("full")), \
                self.assertWarnsRegex(RuntimeWarning, "committed"):
            new, _ = manager.record(ctx, root=self.root, experiment="test")
        self.assertEqual(store.sync(self.root), {"inserted": 1, "already_indexed": 1})
        events = store.history(self.root, self.key)
        self.assertIn(before, events)
        self.assertEqual({e["snapshot_id"] for e in events}, {old, new})
