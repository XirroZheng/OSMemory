"""Exercise the archive audit with the existing file-backed cgroup fixture."""

import json
from unittest import TestCase
from unittest.mock import patch

from memory import MemoryReader
from retrieval.tuning import aggregate

from . import measure, test_measure
from .evidence import audit_stage
from .protocol import REF, config_id


class EvidenceTests(TestCase):
    def setUp(self):
        fixture = test_measure.LiveTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.folder = fixture.args.output
        with patch.object(measure.time, "sleep"), measure.live(fixture.args) as take:
            samples = [take(1, "R21", 96000, 0, i, 13) for i in (REF, 35)]
        self.tables = aggregate(samples, config_key=config_id, blocks=(1,))

    def test_reconstruct_and_reject_unrelated_evidence(self):
        result = audit_stage(self.folder, "redis", self.tables)
        self.assertEqual(result["restored_fields"], 32)
        self.assertEqual(result["cutoff_queries"], 2)
        self.assertEqual(result["cross_instance_rejections"], 16)
        self.assertEqual(result["unrequested_fields"], 2)

    def test_window_log_must_match_physical_counters(self):
        log = self.folder / "rows.jsonl"
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        rows[0]["batch"]["psi_usec"] += 1
        log.write_text("".join(json.dumps(row) + "\n" for row in rows))
        with self.assertRaisesRegex(ValueError, "counter delta"):
            audit_stage(self.folder, "redis", self.tables)

    def test_reject_misattributed_reading(self):
        original = MemoryReader.contexts_for_frames

        def corrupt(reader, frames):
            result = original(reader, frames)
            field = result[frames[0]["snapshot_id"]]["fields"][measure.FIELDS[0]]
            field["last_success"]["provenance"]["line"] += 1
            return result

        with patch.object(MemoryReader, "contexts_for_frames", corrupt), self.assertRaisesRegex(
            ValueError, "incorrect historical evidence"
        ):
            audit_stage(self.folder, "redis", self.tables)
