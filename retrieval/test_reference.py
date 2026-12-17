"""The caller's valid window can be empty after excluding the reference."""
from tempfile import TemporaryDirectory
from unittest import TestCase

import model
from memory import MemoryReader
from memory.manager import record
from . import Query, search, search_report


class ReferenceWindowTests(TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.reader = MemoryReader(root)
        key = "linux.cgroup.cpu.max"
        observer = model.Observer(host_id="host", boot_id="00000000-0000-4000-8000-000000000001")
        instance = model.instance("cgroup", "test")
        self.args = dict(experiment="trial", host_id="host", scope="cgroup", instance_id="test",
                         parameter_ids=(key,))
        selection = model.Selection(mode="explicit", requested_ids=[key], resolved_ids={key: key},
                                    sources=["cgroup"], selectors={}, discovered_ids=[key])
        self.references = []
        for second in (1, 2):
            at = f"2026-12-01T00:00:0{second}Z"
            row = model.observation(observer, key, instance, model.source("cgroup", key),
                                    dict(observed_at=at, monotonic_ns=second), "max 100000", None)
            context = model.context(observer, [row], [], {}, selection=selection, started_at=at, finished_at=at)
            sid, _ = record(context, root=root, experiment="trial")
            self.references.append((dict(reference=context), dict(reference_snapshot_id=sid)))

    def test_reference_at_or_before_start_has_no_history(self):
        for ref in self.references[0]:
            for since in ("2026-12-01T08:00:01+08:00", "2026-12-01T00:00:02Z"):
                with self.subTest(reference=next(iter(ref)), since=since):
                    query = Query(**self.args, **ref, since=since, until="2026-12-01T00:00:03Z")
                    report = search_report(self.reader, query)
                    self.assertEqual(report["stats"]["rounds"], 0)
                    self.assertEqual(report["hits"], [])
                    self.assertEqual(search(self.reader, query), [])

    def test_reference_excludes_itself_and_preserves_an_earlier_cutoff(self):
        for ref in self.references[1]:
            query = Query(**self.args, **ref, since="2026-12-01T00:00:01Z")
            hits = search(self.reader, query)
            self.assertEqual([h["frame"]["snapshot_id"] for h in hits],
                             [self.references[0][1]["reference_snapshot_id"]])
            cutoff = Query(**self.args, **ref, until="2026-12-01T00:00:01Z")
            self.assertEqual(search(self.reader, cutoff), [])

    def test_invalid_explicit_window_is_rejected(self):
        for ref in self.references[0]:
            for until in ("2026-12-01T00:00:01Z", "2026-12-01T00:00:02Z"):
                with self.assertRaisesRegex(ValueError, "since must be earlier"):
                    Query(**self.args, **ref, since="2026-12-01T00:00:02Z", until=until)
