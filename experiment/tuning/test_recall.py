import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from memory.trials import ArchivedTrial, Trial
from retrieval.tuning import aggregate

from . import recall
from .protocol import BLOCKS, GRID, OBJECTIVE, REF, config_id


def grid(prefix, specs):
    trials = []
    for task, (rate, pressure, winner) in specs.items():
        for i in (0, 1, REF):
            period, weight, share = GRID[i]
            for b in BLOCKS["validation"]:
                uid = f"{prefix}-{task}-{i}-{b}"
                trial = Trial(uid, task, OBJECTIVE, b, dict(service="redis", rate=rate, burst=0),
                              {"cpu.max": f"{period * share * 10} {period * 1000}", "cpu.weight": str(weight)},
                              dict(p99_ms=1 if i == winner else 2, ontime_pct=100, batch_p05=4000,
                                   pressure_pct=pressure, throttled_pct=pressure / 2))
                trials.append(ArchivedTrial(trial, uid + "-pre", uid + "-post"))
    return aggregate(trials, config_key=config_id, blocks=BLOCKS["validation"])


class RecallTests(TestCase):
    def setUp(self):
        self.specs = {"near": (99, 5, 0), "far": (180, 60, 0), "match": (110, 95, 1), "target": (100, 5, 0)}
        self.bank = grid("A", self.specs)
        self.probe = grid("B", {"target": (100, 95, 1)})["target"][REF].samples[0].trial

    def test_same_probe_and_sources_except_for_target(self):
        result = recall.retrieve(self.bank, self.probe, "unseen")
        self.assertEqual(result["selected"]["table"], "near")
        self.assertEqual(result["selected"]["table_cpu"], "match")
        self.assertEqual(result["distances"]["match"]["scores"], 0)
        self.assertEqual(result["distances"]["near"]["cpu"], 1)
        repeat = recall.retrieve(self.bank, self.probe, "repeat")
        self.assertEqual(repeat["selected"]["table"], "target")
        del self.bank["target"]
        self.assertEqual(recall.retrieve(self.bank, self.probe, "unseen"), result)
        scores = {r["method"]: r for r in recall.evaluate(result, self.bank["match"])}
        self.assertEqual((scores["table"]["top1"], scores["table_cpu"]["top1"]), (0, 1))
        self.assertEqual(scores["table"]["top3"], 1)

    def test_distinct_service_rejected(self):
        self.probe.features["service"] = "nginx"
        with self.assertRaisesRegex(ValueError, "incomparable"):
            recall.retrieve(self.bank, self.probe, "unseen")

    def test_rebuild_before_scoring_and_detect_reused_seeds(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        out = root / "result"
        ab, c = root / "ab", root / "c"
        tables = {stage: grid(stage, self.specs) for stage in "ABC"}
        seeds = dict(A=1, B=2, C=3)
        reads = []

        def read(folder, service, stage):
            label = "C" if folder.is_relative_to(c) else "A" if stage == "matrix" else "B"
            reads.append(label)
            return tables[label], {"seed": seeds[label]}

        self.enterContext(patch.multiple(recall, SERVICES=("redis",), TEST=tuple(self.specs),
                                         source_bank=read, audit_stage=lambda *_: {}))
        recall.run(ab, out)
        path = out / "retrieval.json"
        frozen = path.read_text()
        path.write_text("{}")
        with self.assertRaisesRegex(ValueError, "lock"):
            recall.run(ab, out, c)
        self.assertNotIn("C", reads)
        path.write_text(frozen)
        seeds["C"] = seeds["B"]
        with self.assertRaisesRegex(ValueError, "incompatible C"):
            recall.run(ab, out, c)
        seeds["C"] = 3
        recall.run(ab, out, c)
        results = json.loads((out / "summary.json").read_text())["results"]
        self.assertEqual(results["repeat"]["counts"]["table"]["top1"], 20)
        self.assertEqual(sum(results["unseen"]["source_winner_support_targets"].values()), 4)
