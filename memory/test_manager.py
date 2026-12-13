"""Joint snapshot publication, version history and retention invariants."""
from contextlib import closing
from pathlib import Path
import json
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from collection import read
import model
from snapshot import store as snapshots
from . import manager, store


class ManagerTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "memory.sqlite3"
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
        store.ingest(self.db, [other_host, skipped, sparse, unfinished, denied, first, other_experiment])
        args = dict(experiment="test", host_id="a", scope="cgroup", instance_id="example-cgroup-a")
        result = manager.context_at(self.db, [self.key, "linux.cgroup.cpu.stat"], at="2026-12-01T08:00:04+08:00", **args)
        self.assertEqual(result["anchor"]["snapshot_id"], sparse.name)
        field = result["fields"][self.key]
        self.assertEqual(field["coverage_at_anchor"], "not_requested")
        self.assertEqual(field["latest_attempt"]["status"], "skipped")
        self.assertEqual(field["latest_attempt"]["provenance"]["field"], "skipped")
        self.assertNotIn("target", field["latest_attempt"])
        self.assertEqual(field["latest_failure_since_success"]["snapshot_id"], denied.name)
        self.assertEqual(field["last_success"]["age_seconds"], 3)
        self.assertEqual(field["last_success"]["provenance"], {"file": str(first / "observations.jsonl"), "line": 1})
        self.assertIsNone(result["fields"]["linux.cgroup.cpu.stat"]["last_success"])
        before = manager.context_at(self.db, self.key, at="2026-12-01T00:00:00Z", **args)
        self.assertIsNone(before["anchor"])
        self.assertEqual(before["fields"][self.key]["coverage_at_anchor"], "no_snapshot")

    def test_disappearing_table_field_preserves_coverage(self):
        from collection.providers import linux

        key = "os.meminfo.Fixture"
        def capture():
            return manager.record(read(key, sources=("procfs",)), self.db, root=self.root, experiment="test")

        with patch.object(linux, "text", side_effect=["Fixture: 5 kB\n", "Other: 1 kB\n"]):
            first, _ = capture()
            _, last = capture()
        result = manager.context_at(self.db, key, experiment="test", host_id=last["observer"]["host_id"],
                                    scope="system", instance_id="system", at=last["finished_at"])
        field = result["fields"][key]
        self.assertEqual(field["coverage_at_anchor"], "skipped")
        self.assertEqual(field["latest_attempt"]["status"], "skipped")
        self.assertEqual(field["last_success"]["snapshot_id"], first.name)
        self.assertEqual(field["last_success"]["observation"]["value"], 5)
        self.assertEqual([r["status"] for r in store.history(self.db, key, scope="system")], ["ok", "skipped"])

    def test_context_at_stays_within_target_and_boot(self):
        first = self.capture(1)
        replaced = self.capture(2, instance="replacement", denied=True)
        reboot = self.capture(3, boot="00000000-0000-4000-8000-000000000002", skip_key=self.key)
        store.ingest(self.db, [reboot, first, replaced])
        args = dict(experiment="test", host_id="a", scope="cgroup")
        def field(instance, second):
            return manager.context_at(self.db, self.key, instance_id=instance,
                                      at=f"2026-12-01T00:00:{second:02d}Z", **args)["fields"][self.key]
        self.assertEqual(field("example-cgroup-a", 1)["coverage_at_anchor"], "ok")
        self.assertEqual(field("example-cgroup-a", 2)["coverage_at_anchor"], "other_instance")
        self.assertIsNone(field("replacement", 2)["last_success"])
        self.assertIsNone(field("example-cgroup-a", 3)["last_success"])
        self.assertEqual(field("example-cgroup-a", 3)["latest_attempt"]["status"], "skipped")

    def test_no_history_outside_target_or_before_first_sample(self):
        path = self.capture(1)
        store.ingest(self.db, [path])
        self.assertFalse(store.history(self.db, self.key, instance_id="other"))
        self.assertFalse(store.history(self.db, self.key, until="2026-12-01T00:00:01Z"))
        self.assertEqual(store.history(self.db, self.key, since="2026-12-01T00:00:01Z")[0]["observation"]["value"], "200000 100000")

    def test_stream_order_and_observed_changes(self):
        new = self.capture(2, quota=300000)
        old = self.capture(1)
        failed = self.capture(3, denied=True)
        reboot = self.capture(4, boot="00000000-0000-4000-8000-000000000002")
        other = self.capture(1, host="b")
        store.ingest(self.db, [new, other, failed, reboot, old])
        self.assertEqual([v["snapshot_id"] for v in manager.versions(self.db, "test", "a")],
                         [old.name, new.name, failed.name, reboot.name])
        self.assertEqual(manager.versions(self.db, "test", "a", at="2026-12-01T00:00:02Z")["snapshot_id"], new.name)
        self.assertIsNone(manager.versions(self.db, "test", "a", at="2026-12-01T00:00:00Z"))
        self.assertEqual(manager.changes(self.db, old.name, new.name, self.key)["items"][0]["result"], "changed")
        self.assertEqual(manager.changes(self.db, new.name, failed.name, self.key)["items"][0]["result"],
                         "reading_unavailable")
        self.assertEqual({x["result"] for x in manager.changes(self.db,old.name,reboot.name,self.key)["items"]},
                         {"no_matching_observation"})
        self.assertFalse(manager.changes(self.db,old.name,new.name,"linux.cgroup.memory.current")["before_coverage"]["requested"])

    def test_retention_deduplicates_and_recovers(self):
        old, latest = self.capture(1), self.capture(2)
        other = self.capture(1, host="b")
        keep = self.capture(1, experiment="outside")
        store.ingest(self.db, [old, latest, other, keep])
        def counts():
            with store.connection(self.db) as db:
                return tuple(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                             for table in ("snapshots", "pending_deletes"))
        self.assertEqual(counts(), (4,0))
        cutoff = "2026-12-02T00:00:00Z"
        preview = manager.retention(self.db, self.root, "test", cutoff)
        self.assertEqual([c["snapshot_id"] for c in preview["candidates"]], [old.name])
        self.assertTrue(old.exists())
        with patch.object(Path, "unlink", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            manager.retention(self.db, self.root, "test", cutoff, apply=True)
        self.assertEqual(counts(), (3,1))
        self.assertEqual(store.sync(self.db,self.root), {"inserted": 0, "already_indexed": 3})
        self.assertEqual(counts(), (3,0))
        manager.retention(self.db,self.root,"test",cutoff,keep_last=0,apply=True)
        self.assertTrue(keep.exists())
        self.assertEqual(store.get_snapshot(self.db,keep.name)["context"]["records"][0]["parameter_id"],self.key)
        self.assertEqual(store.rebuild(self.db,self.root)["inserted"],1)
        store.delete_experiment(self.db,"outside",self.root)
        self.assertEqual(counts(), (0,0))

    def test_preview_includes_unindexed_and_protects_cutoff(self):
        first = self.capture(1)
        boundary = self.capture(2)
        policy = manager.retention(self.db,self.root,"test","2026-12-01T00:00:02Z",keep_last=0)
        self.assertFalse(self.db.exists())
        self.assertEqual([r["snapshot_id"] for r in policy["candidates"]],[first.name])
        self.assertEqual([r["snapshot_id"] for r in policy["retained"]],[boundary.name])

    def test_comparison_reads_only_indexed_ranges(self):
        old, new = self.capture(1), self.capture(2, quota=300000)
        store.ingest(self.db, [old, new])
        with patch.object(snapshots, "load_context", side_effect=AssertionError("reopened archive")):
            result = manager.changes(self.db, old.name, new.name, self.key)
        self.assertEqual(result["items"], snapshots.compare(old, new)["items"])

    def test_retention_rejects_changed_protected_archive(self):
        old, keep = self.capture(1), self.capture(2)
        store.ingest(self.db, [old,keep])
        path = keep / "manifest.json"
        manifest = json.loads(path.read_bytes())
        manifest["collection"]["trigger"] = "altered"
        path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError,"missing or changed"):
            manager.retention(self.db,self.root,"test","2026-12-02T00:00:00Z",apply=True)
        self.assertTrue(old.exists())
        self.assertEqual(len(store.list_snapshots(self.db)),2)

    def test_reject_incompatible_index(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(f"PRAGMA application_id={store.APPLICATION_ID}")
            db.execute(f"PRAGMA user_version={store.SCHEMA_VERSION-1}")
        with self.assertRaisesRegex(ValueError, "expected a current"):
            store.sync(self.db, self.root)

    def test_recovery_without_recapture(self):
        old = self.capture(1)
        store.ingest(self.db, [old])
        before = store.history(self.db, self.key)[0]
        new = self.capture(2)
        archive = snapshots.open_archive(new)
        with patch.object(snapshots, "publish", return_value=archive), \
                patch.object(store, "register", side_effect=sqlite3.OperationalError("busy")), \
                self.assertRaisesRegex(ValueError, new.name):
            manager.record(archive.context, self.db, root=self.root)
        self.assertEqual(store.sync(self.db,self.root),{"inserted":1,"already_indexed":1})
        self.assertEqual(store.history(self.db, self.key)[0],before)
        with store.connection(self.db) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0],store.SCHEMA_VERSION)
            self.assertEqual(db.execute("SELECT count(*) FROM entries").fetchone()[0], 2)
