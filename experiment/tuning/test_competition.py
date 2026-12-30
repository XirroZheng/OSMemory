import json
from unittest import TestCase
from unittest.mock import patch

from . import competition as c, measure, test_measure
from .protocol import REF


class CompetitionTests(TestCase):
    def setUp(self):
        self.fixture = test_measure.LiveTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.args = self.fixture.args
        self.args.mode = "competition"
        self.enterContext(patch.object(measure.time, "sleep"))

    def test_paired_orders_and_independent_requests(self):
        seeds = set()
        for stage, n in zip("ABC", (432, 12, 432)):
            jobs = list(c.schedule(stage, 200000, 450000))
            self.assertEqual(len(set(jobs)), n)
            left, right = ({j for k, j in jobs if k == w} for w in c.WEIGHTS)
            self.assertEqual(left, right)
            current = {j[-1] for j in left}
            self.assertEqual(len(current), 3)
            self.assertTrue(seeds.isdisjoint(current))
            seeds.update(current)

    def test_full_pipeline_uses_hidden_weight_only_for_diagnostics(self):
        out = self.args.output
        with patch.object(c, "BLOCKS", (1,)), patch.object(c, "TASKS", ("R23",)):
            c.run(self.args)
        rows = [json.loads(line) for line in (out / "rows.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 146)
        self.assertEqual({r["batch_weight"] for r in rows}, {100, 200})
        cases = json.loads((out / "locked.json").read_text())
        self.assertEqual(cases[0]["selected"], cases[1]["selected"])
        self.assertEqual({r["config"] for r in rows if r["store"].startswith("B/")}, {REF})
        self.assertEqual(len(json.loads((out / "results.json").read_text())["paired"]), 12)

    def test_batch_drift_and_driver_failure_stop_the_run(self):
        with self.assertRaisesRegex(ValueError, "batch weight"):
            measure.check_settings({"records": []}, {}, 200)
        with patch.object(measure, "command", side_effect=RuntimeError("drain timeout")):
            self.args.output.mkdir()
            with self.assertRaisesRegex(RuntimeError, "drain timeout"):
                c.collect(self.args, measure.command, "A", set())
        self.assertEqual(json.loads((self.args.output / "failed.json").read_text())["stage"], "A")
        self.assertFalse((self.args.output / "locked.json").exists())

    def test_paired_summary_validates_locked_results(self):
        root = self.args.output.parent
        self.args.output = root / "redis"
        with patch.object(c, "BLOCKS", (1,)), patch.object(c, "TASKS", ("R24",)), \
                patch.object(c, "SERVICES", ("redis",)):
            c.run(self.args)
            c.summarize(root)
            summary = json.loads((root / "summary.json").read_text())
            self.assertEqual(summary["probes"], 2)
            self.assertEqual(summary["paired"]["cpu-table"]["ties"], 2)
            (self.args.output / "locked.json").write_text("[]")
            with self.assertRaisesRegex(ValueError, "modified"):
                c.summarize(root)

    def test_no_feasible_configs_are_reported(self):
        from .test_reuse import table

        grid = table([1, 2], "C")
        for r in grid.values():
            r.metrics["batch_p05"] = 0
        case = dict(task="R23", weight="100", block=1, table=0,
                    winners={"100": 0, "200": 1}, selected={"cpu": "200"})
        for row in c.evaluate(case, grid):
            self.assertIsNone(row["best_ms"])
            self.assertEqual((row["success"], row["feasible"]), (0, 0))
