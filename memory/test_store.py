"""Transactional replay, filtering and comparison of dynamically discovered parameters."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from collection import Options, engine
from collection.providers import linux, local
from snapshot import log, store as snapshots
from .retention import delete_experiment
from . import manager, store


class IndexTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.src = self.root/"sources"
        self.src.mkdir()
        (self.src/"number").write_text("0\n")
        self.enterContext(patch.object(linux,"SYSCTL",self.src))
        self.key = "linux.number"
        self.archive = self.root / "runs"
        self.options = Options((self.key,))

    def capture(self):
        return manager.record(engine.execute(self.options), root=self.archive, experiment="trial")

    def test_same_id_once_and_rebuild(self):
        sid, manifest = self.capture()
        store.sync(self.archive)
        self.assertEqual(store.sync(self.archive)["already_indexed"], 1)
        expected = store.history(self.archive, [self.key, self.key])
        self.assertEqual(len(expected), 1)
        self.assertEqual(expected[0]["observation"]["value"], "0")
        self.assertEqual(store.rebuild(self.archive)["inserted"], 1)
        self.assertEqual(store.history(self.archive, self.key), expected)
        self.assertEqual(store.get_snapshot(self.archive, sid)["manifest"], manifest)

    def test_wrong_segment_is_rejected(self):
        with patch.object(log, "MAX_FRAMES", 1):
            self.capture()
            self.capture()
        one, two = (self.archive / "segments").glob("*.seg")
        one.write_bytes(two.read_bytes())
        with self.assertRaises(ValueError):
            store.rebuild(self.archive)

    def test_rebuild_rollback(self):
        sid, _ = self.capture()
        store.sync(self.archive)
        payload = next((self.archive / "segments").glob("*.seg"))
        idx = payload.with_suffix(".idx")
        cached = idx.read_bytes()
        original = payload.read_bytes()
        payload.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "truncated"):
            store.rebuild(self.archive)
        self.assertEqual(idx.read_bytes(), cached)
        with self.assertRaisesRegex(ValueError, "truncated"):
            store.history(self.archive, self.key)
        payload.write_bytes(original)
        self.assertEqual(store.history(self.archive, self.key)[0]["snapshot_id"], sid)

    def test_coverage_gaps(self):
        self.capture()
        (self.src/"number").unlink()
        self.capture()
        self.options=Options(("os.meminfo.MemFree",))
        self.capture()
        rows=store.history(self.archive,self.key)
        self.assertEqual([r["status"] for r in rows],["ok","skipped","not_requested"])
        self.assertEqual(rows[0]["provenance"]["line"],1)
        self.assertEqual(rows[1]["provenance"]["field"],"skipped")
        self.assertEqual(rows[2]["provenance"]["field"],"selection")

    def test_missing_prefix_field_does_not_depend_on_other_matches(self):
        self.options = Options(sources=("sysctl",), include_prefixes=("linux.num",),
                               exclude_prefixes=("linux.num_excluded",))
        first, _ = self.capture()
        (self.src / "number").unlink()
        second, _ = self.capture()
        for key, status in (("linux.num_missing", "not_discovered"),
                            ("linux.num_excluded", "not_requested"), ("linux.other", "not_requested")):
            rows = store.history(self.archive, key)
            self.assertEqual([r["status"] for r in rows], [status, status])
        change = manager.changes(self.archive, first, second, self.key)
        self.assertEqual(change["after_coverage"]["gap"], "not_discovered")
        self.assertIsNone(change["after_coverage"]["requested"])

    def test_mixed_sources_same_system_context(self):
        self.options=Options((self.key,"os.meminfo.MemAvailable","os.meminfo.MemFree"))
        path,m=self.capture()
        fields = manager.context_at(self.archive,self.options.ids,host_id=m["observer"]["host_id"],experiment="trial",
                                    scope="system",instance_id="system",at=m["finished_at"])["fields"]
        self.assertTrue(all(f["last_success"]["snapshot_id"] == path for f in fields.values()))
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
        result=manager.changes(self.archive,first,second,"os.node.x")
        self.assertEqual(result["counts"]["unchanged"],2)
        self.assertEqual(result["items"],snapshots.compare(first,second,store=self.archive)["items"])
        rows=store.history(self.archive,"os.node.x")
        self.assertEqual(len({r["observation"]["target"]["instance_id"] for r in rows}),2)

    def test_retention_ignores_unrelated_files(self):
        self.capture()
        other = self.archive / "notes.txt"
        other.touch()
        delete_experiment(self.archive, "trial")
        self.assertTrue(other.exists())
        self.assertEqual(store.list_snapshots(self.archive), [])

    def test_filter_and_timestamp_validation(self):
        self.capture()
        self.assertFalse(store.history(self.archive,self.key,experiment="another"))
        self.assertFalse(store.history(self.archive,self.key,scope="cgroup"))
        with self.assertRaises(ValueError):
            store.history(self.archive,self.key,until="2026-12-01")
        with self.assertRaises(ValueError):
            store.history(self.archive,[])
