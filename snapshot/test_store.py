"""A snapshot is independent from the host's current discovery results."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from collection import engine, prepare, read
from collection.providers import linux
from . import log, store


class ArchiveTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root/"new_param").write_text("max 100000\n")
        self.enterContext(patch.object(linux,"SYSCTL",self.root))
        self.archive = self.root / "runs"
        self.original = read("linux.new_param")
        self.sid, self.manifest = store.save(self.original, store=self.archive, experiment="audit")

    def capture(self):
        return store.save(read("linux.new_param"), store=self.archive, experiment="audit")

    def test_only_facts_on_disk(self):
        self.assertEqual(len(list((self.archive / "segments").glob("*.seg"))), 1)
        with patch.object(engine,"execute",side_effect=AssertionError):
            m, context = store.load_context(self.sid, store=self.archive)
        self.assertEqual(context, self.original)
        rows = context["records"]
        self.assertEqual(self.manifest,m)
        self.assertEqual(m["selection"]["discovered_ids"],["linux.new_param"])
        self.assertEqual(rows[0]["value"],"max 100000")
        self.assertEqual(rows[0]["source"],{"reader":"sysctl","locator":str(self.root/"new_param")})

    def test_heterogeneous_cgroups_round_trip_after_name_discovery(self):
        paths = [self.root / name for name in ("front", "back")]
        for path in paths:
            path.mkdir()
            (path / "cpu.stat").write_text("usage_usec 1\n")
        (paths[0] / "cpu.max").write_text("max 100000\n")

        def bind(path, stack, *, mounts):
            return linux.targets.Directory(path, path, {"path": path.name}, path.name)

        self.enterContext(patch.object(linux.targets, "find_cgroup", bind))
        self.enterContext(patch.object(linux.targets, "cgroup_mounts", return_value=[]))
        for prefixes, status in (((), "complete"), (("linux.cgroup.cpu.",), "partial")):
            read_round = prepare(cgroups=paths, discovery="once", include_prefixes=prefixes, sources=("cgroup",))
            for _ in range(2):
                context = read_round()
                sid, _ = store.save(context, store=self.archive)
                self.assertEqual(context["status"], status)
                self.assertEqual(store.load_context(sid, store=self.archive)[1], context)

    def test_checksum(self):
        path = next((self.archive / "segments").glob("*.seg"))
        raw = bytearray(path.read_bytes())
        raw[log.HEADER.size] ^= 1
        path.write_bytes(raw)
        with self.assertRaisesRegex(ValueError,"checksum"):
            store.load_context(self.sid, store=self.archive)

    def test_manifest_corruption(self):
        self.manifest["counts"]["ok"] += 1
        with self.assertRaisesRegex(ValueError,"disagrees"):
            store._validate(self.sid, self.manifest, self.original["records"])

    def test_bad_observation_even_with_new_checksum(self):
        original = self.original["records"][0]
        for mutation in ("wrong_host","missing_value","status","unexpected","duplicate"):
            with self.subTest(mutation=mutation):
                row=deepcopy(original)
                if mutation=="wrong_host":
                    row["target"]["host_id"]="other"
                if mutation=="missing_value":
                    del row["value"]
                if mutation=="status":
                    row["status"]="unknown"
                if mutation=="unexpected":
                    row["unexpected"]="fixture"
                rows = [row] * (2 if mutation == "duplicate" else 1)
                with self.assertRaises(ValueError):
                    store._validate(self.sid, self.manifest, rows)

    def test_unsupported_version(self):
        self.manifest["snapshot_version"]="0"
        with self.assertRaisesRegex(ValueError,"unsupported"):
            store._validate(self.sid, self.manifest, self.original["records"])

    def test_partial_with_no_readable_parameters(self):
        (self.root/"new_param").unlink()
        path, m = self.capture()
        self.assertEqual(m["status"],"partial")
        self.assertEqual(m["counts"]["skipped"],1)
        self.assertEqual(store.load_context(path, store=self.archive)[1]["records"],[])

    def test_publication_is_atomic(self):
        with patch.object(log.os,"replace",side_effect=OSError("fixture")),self.assertRaises(OSError):
            self.capture()
        with log.open_log(self.archive) as journal:
            seg, = journal.segments
            self.assertEqual(seg["count"], 1)
            self.assertGreater(journal.check(seg), seg["end"])
        self.capture()
        with log.open_log(self.archive) as journal:
            seg, = journal.segments
            self.assertEqual(len(list(store.scan(journal, seg))), 2)
            self.assertEqual(journal.check(seg), seg["end"])

    def test_repeated_and_changed_values(self):
        second,_=self.capture()
        self.assertEqual(store.compare(self.sid,second,store=self.archive)["counts"]["unchanged"],1)
        (self.root/"new_param").write_text("0\n")
        third,_=self.capture()
        self.assertEqual(store.compare(self.sid,third,store=self.archive)["counts"]["changed"],1)
