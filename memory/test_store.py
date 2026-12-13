"""Transactional replay, filtering and comparison of dynamically discovered parameters."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from collection import Options, engine
from collection.providers import linux, local
from snapshot import store as snapshots
from . import manager, store


class IndexTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root/"history.db"
        self.src = self.root/"sources"
        self.src.mkdir()
        (self.src/"number").write_text("0\n")
        self.enterContext(patch.object(linux,"SYSCTL",self.src))
        self.key = "linux.number"
        self.archive = self.root / "runs"
        self.options = Options((self.key,))

    def capture(self):
        return manager.record(engine.execute(self.options), self.db, root=self.archive, experiment="trial")

    def test_same_id_once_and_rebuild(self):
        path, m = self.capture()
        self.assertEqual(store.ingest(self.db,[path])["already_indexed"],1)
        expected=store.history(self.db,[self.key,self.key])
        self.assertEqual(len(expected),1)
        self.assertEqual(expected[0]["observation"]["value"], "0")
        self.assertEqual(store.rebuild(self.db,self.archive)["inserted"],1)
        self.assertEqual(store.history(self.db,self.key),expected)
        with store.connection(self.db) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertEqual(tables,{"snapshots","entries","pending_deletes"})
            self.assertNotIn("manifest", {r[1] for r in db.execute("PRAGMA table_info(snapshots)")})
            self.assertNotIn("record", {r[1] for r in db.execute("PRAGMA table_info(entries)")})
            self.assertEqual(db.execute("SELECT digest FROM snapshots").fetchone()[0], snapshots.digest(m))
        self.assertEqual(store.get_snapshot(self.db, path.name)["manifest"], m)

    def test_conflicting_ingest_rolls_back(self):
        path, m=self.capture()
        m["experiment_id"]="other"
        (path/"manifest.json").write_text(json.dumps(m))
        fresh,_=snapshots.save(engine.execute(self.options), store=self.archive, experiment="trial")
        with self.assertRaisesRegex(ValueError,"same snapshot ID"):
            store.ingest(self.db,[fresh,path])
        self.assertEqual(len(store.list_snapshots(self.db)),1)
        with self.assertRaisesRegex(ValueError,"no longer matches"):
            store.get_snapshot(self.db,path.name)

    def test_rebuild_rollback(self):
        path,_=self.capture()
        payload = path / "observations.jsonl"
        original = payload.read_bytes()
        payload.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "checksum"):
            store.rebuild(self.db, self.archive)
        self.assertEqual([s["snapshot_id"] for s in store.list_snapshots(self.db)], [path.name])
        with self.assertRaisesRegex(ValueError, "checksum"):
            store.history(self.db, self.key)
        payload.write_bytes(original)
        self.assertEqual(store.history(self.db, self.key)[0]["observation"]["value"], "0")

    def test_coverage_gaps(self):
        self.capture()
        (self.src/"number").unlink()
        self.capture()
        self.options=Options(("os.meminfo.MemFree",))
        self.capture()
        rows=store.history(self.db,self.key)
        self.assertEqual([r["status"] for r in rows],["ok","skipped","not_requested"])
        self.assertEqual(rows[0]["provenance"]["line"],1)
        self.assertEqual(rows[1]["provenance"]["field"],"skipped")
        self.assertEqual(rows[2]["provenance"]["field"],"selection")

    def test_mixed_sources_same_system_context(self):
        self.options=Options((self.key,"os.meminfo.MemAvailable","os.meminfo.MemFree"))
        path,m=self.capture()
        fields = manager.context_at(self.db,self.options.ids,host_id=m["observer"]["host_id"],experiment="trial",
                                    scope="system",instance_id="system",at=m["finished_at"])["fields"]
        self.assertTrue(all(f["last_success"]["snapshot_id"] == path.name for f in fields.values()))
        self.assertEqual(fields["os.meminfo.MemAvailable"]["last_success"]["observation"]["source"]["unit"],"kB")

    def test_multiple_instances_remain_distinct(self):
        rt = self.root/"runtime"
        rt.mkdir()
        (rt/"node").touch()
        item = {"group":"cpu","samples":[{"labels":{"cpu":str(i)},"value":i} for i in range(2)]}
        self.options=Options(("node_x",),sources=("node",))
        with patch.object(local,"RUNTIME",rt),patch.object(local,"node",return_value=({"node_x":item},{})):
            first,_=self.capture()
            item["samples"].reverse()
            second,_=self.capture()
        result=manager.changes(self.db,first.name,second.name,"os.node.x")
        self.assertEqual(result["counts"]["unchanged"],2)
        self.assertEqual(result["items"],snapshots.compare(first,second)["items"])
        rows=store.history(self.db,"os.node.x")
        self.assertEqual(len({r["observation"]["target"]["instance_id"] for r in rows}),2)

    def test_retention_rejects_unrelated_files(self):
        path,_=self.capture()
        other=path/"notes.txt"
        other.touch()
        with self.assertRaisesRegex(ValueError,"unexpected file"):
            store.delete_experiment(self.db,"trial",self.archive)
        self.assertTrue(other.exists())
        self.assertEqual(len(store.list_snapshots(self.db)),1)

    def test_filter_and_timestamp_validation(self):
        self.capture()
        self.assertFalse(store.history(self.db,self.key,experiment="another"))
        self.assertFalse(store.history(self.db,self.key,scope="cgroup"))
        with self.assertRaises(ValueError):
            store.history(self.db,self.key,until="2026-12-01")
        with self.assertRaises(ValueError):
            store.history(self.db,[])
