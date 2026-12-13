"""A snapshot is independent from the host's current discovery results."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from collection import engine, read
from collection.providers import linux
from . import store


class ArchiveTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root/"new_param").write_text("max 100000\n")
        self.enterContext(patch.object(linux,"SYSCTL",self.root))
        self.archive = self.root / "runs"
        self.original = read("linux.new_param")
        self.path, self.manifest = store.save(self.original, store=self.archive, experiment="audit")

    def capture(self):
        return store.save(read("linux.new_param"), store=self.archive, experiment="audit")

    def test_only_facts_on_disk(self):
        self.assertEqual({p.name for p in self.path.iterdir()},{"manifest.json","observations.jsonl"})
        with patch.object(engine,"execute",side_effect=AssertionError):
            m, context = store.load_context(self.path)
        self.assertEqual(context, self.original)
        rows = context["records"]
        self.assertEqual(self.manifest,m)
        self.assertEqual(m["selection"]["discovered_ids"],["linux.new_param"])
        self.assertEqual(rows[0]["value"],"max 100000")
        self.assertEqual(rows[0]["source"],{"reader":"sysctl","locator":str(self.root/"new_param")})

    def test_checksum(self):
        (self.path/"observations.jsonl").write_bytes(b"")
        with self.assertRaisesRegex(ValueError,"checksum"):
            store.load_context(self.path)

    def test_manifest_corruption(self):
        self.manifest["counts"]["ok"] += 1
        (self.path/"manifest.json").write_bytes(store.encode(self.manifest))
        with self.assertRaisesRegex(ValueError,"disagrees"):
            store.load_context(self.path)

    def test_bad_observation_even_with_new_checksum(self):
        data = self.path/"observations.jsonl"
        original = json.loads(data.read_bytes())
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
                payload=store.encode(row)*(2 if mutation=="duplicate" else 1)
                data.write_bytes(payload)
                self.manifest["observations_sha256"]=sha256(payload).hexdigest()
                (self.path/"manifest.json").write_bytes(store.encode(self.manifest))
                with self.assertRaises(ValueError):
                    store.load_context(self.path)

    def test_unsupported_version(self):
        self.manifest["snapshot_version"]="0"
        (self.path/"manifest.json").write_bytes(store.encode(self.manifest))
        with self.assertRaisesRegex(ValueError,"unsupported"):
            store.load_context(self.path)

    def test_partial_with_no_readable_parameters(self):
        (self.root/"new_param").unlink()
        path, m = self.capture()
        self.assertEqual(m["status"],"partial")
        self.assertEqual(m["counts"]["skipped"],1)
        self.assertEqual(store.load_context(path)[1]["records"],[])

    def test_publication_is_atomic(self):
        with patch.object(Path,"rename",side_effect=OSError("fixture")),self.assertRaises(OSError):
            self.capture()
        self.assertEqual(list(self.archive.iterdir()), [self.path])

    def test_repeated_and_changed_values(self):
        second,_=self.capture()
        self.assertEqual(store.compare(self.path,second)["counts"]["unchanged"],1)
        (self.root/"new_param").write_text("0\n")
        third,_=self.capture()
        self.assertEqual(store.compare(self.path,third)["counts"]["changed"],1)
