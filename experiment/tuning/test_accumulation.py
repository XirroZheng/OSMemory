import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from client import ToolCall, Turn

from . import accumulation as a, competition, measure, test_measure
from .protocol import REF
from .test_recall import grid
from .test_replay import client


class AccumulationTest(TestCase):
    def test_balanced_schedule_and_nonoverlapping_acceptance(self):
        jobs = list(a.schedule(200000, 10000))
        self.assertEqual(len(jobs), 32)
        self.assertEqual(sum(len(j[-1]) for j in jobs), 272)
        for w in a.TASKS:
            weights = [j[-2] for j in jobs if j[2] == w]
            self.assertEqual(weights.count(100), 4)
            self.assertEqual(weights.count(200), 4)
        seeds = {job[-1] for _, job in competition.schedule("C", 200000, 10000, a.TASKS)}
        self.assertTrue(seeds.isdisjoint(10500 + j[1] for j in jobs))

    def test_arm_views_exclude_future_and_separate_old_from_recent(self):
        table = grid("A", {"R21": (95, 5, 0)})["R21"]
        past = [row.samples[b] for b in range(2) for row in table.values()]
        probe = table[REF].samples[2].trial
        labels = a.menu_labels(9)
        with patch.object(a, "TASKS", ("R21",)):
            def view(arm):
                return a.history(arm, past, probe, labels)
            self.assertEqual(view("current"), ([], []))
            self.assertEqual(len(view("winner")[0][1]), 1)
            self.assertEqual(len(view("raw")[0][1]), 6)
            self.assertEqual(len(view("table")[0][1]), 3)
            self.assertNotIn("pressure_pct", str(view("table")))
            self.assertEqual(view("memory"), view("latest"))
            table[REF].samples[1].trial.metrics["pressure_pct"] = 80
            self.assertEqual(view("memory"), view("frozen"))
            self.assertNotEqual(view("memory"), view("latest"))
            past.append(table[REF].samples[2])
            with self.assertRaisesRegex(ValueError, "future"):
                view("memory")

    def test_prefix_selection_uses_only_visible_feedback_and_carries_early_stop(self):
        feedback = grid("F", {"R21": (95, 5, 0)})["R21"]
        heldout = grid("C", {"R21": (95, 5, 1)})["R21"]
        probes = [feedback[i].samples[0] for i in (REF, 0, 1)]
        heldout[0].samples[0].trial.metrics["batch_p05"] = 1
        curve = a.budget_curve(probes, heldout)
        self.assertEqual([r["config"] for r in curve], [REF, 0, 0, 0])
        self.assertEqual([r["tests"] for r in curve], [1, 2, 3, 3])
        self.assertEqual([r["success"] for r in curve], [0, 0, 0, 0])
        self.assertEqual(curve[1]["passing_windows"], curve[1]["windows"] - 1)
        probes[-1].trial.metrics["p99_ms"] = 0.1
        changed = a.budget_curve(probes, heldout)
        self.assertEqual(changed[:2], curve[:2])
        self.assertEqual(changed[2]["success"], 1)
        for bad in ([], probes[1:], [probes[0], probes[0]]):
            with self.assertRaises(ValueError):
                a.budget_curve(bad, heldout)

    def test_budgets_reject_mixed_model_plans_before_pooling(self):
        with TemporaryDirectory() as tmp, patch.object(a, "SERVICES", ("redis", "nginx")):
            for service in a.SERVICES:
                folder = Path(tmp) / service
                folder.mkdir()
                (folder / "plan.json").write_text(json.dumps(dict(schedule=[], model="test", endpoint=service)))
            with self.assertRaisesRegex(ValueError, "inconsistent model"):
                a.budgets(Path(tmp))

    def test_invalid_or_repeated_labels_never_call_actuator(self):
        seen = []
        tools = a.Measurements({0: "A00", REF: "A01", 1: "A02", 2: "A03", 3: "A04"}, seen.append)
        for label in ("A01", "A99", "A00", "A00", "A02", "A03", "A04"):
            tools.invoke("measure", json.dumps({"label": label}))
        self.assertEqual(seen, [0, 1, 2])

    def test_main_l3_writes_handoff_reset_lock_and_offline_scoring(self):
        f = test_measure.LiveTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.enterContext(patch.object(measure.time, "sleep"))
        self.enterContext(patch.multiple(a, SERVICES=("redis",), TASKS=("R21",), WEIGHTS=(100, 200), HALF=1))
        self.enterContext(patch.object(competition, "BLOCKS", (1,)))
        root = f.args.output
        folder = root / "redis"
        root.mkdir()
        argv = [str(folder), "--service", "redis", "--cap", "200000", "--seed", "3",
                "--binary", str(f.args.binary), "--load", str(f.args.load)]
        model = client("test", "")

        def turn(prompt, *, history, tools, **kwargs):
            if not history:
                label = tools[0]["parameters"]["properties"]["label"]["enum"][0]
                return Turn("test", "", (ToolCall("m", "measure", json.dumps({"label": label})),))
            label = json.loads(history[0][0].calls[0].arguments)["label"]
            return Turn("test", "FINAL=" + label)
        model.turn.side_effect = turn
        with patch.object(a, "load_model", return_value=model):
            a.main(["run", *argv])
        self.assertEqual(model.turn.call_count, 32)
        lock = folder / "locked.json"
        rows = json.loads(lock.read_text())
        post = {r["arm"]: r for r in rows if r["epoch"] == 2}
        self.assertEqual(len(post["handoff"]["evidence"]), 4)
        self.assertEqual(post["reset"]["evidence"], [])
        self.assertEqual(post["current"]["evidence"], [])
        self.assertTrue(all(r["config"] is not None for r in rows))
        first = {r["arm"]: r["trials"] for r in rows if r["epoch"] == 1}
        for arm in ("memory", "table", "raw", "latest", "frozen"):
            self.assertEqual(post[arm]["evidence"], first[arm])
        original = lock.read_text()
        choice = post["memory"]["config"]
        post["memory"]["config"] = REF
        lock.write_text(json.dumps(rows))
        with self.assertRaisesRegex(ValueError, "decision"):
            a.main(["score", *argv])
        post["memory"]["config"] = choice
        post["memory"]["evidence"] = first["table"]
        lock.write_text(json.dumps(rows))
        with self.assertRaisesRegex(ValueError, "evidence"):
            a.main(["score", *argv])
        self.assertFalse((folder / "acceptance").exists())
        for field in ("model", "prompt_digest"):
            modified = json.loads(original)
            row = next(r for r in modified if r["arm"] == "memory")
            row["response"][field] = "changed"
            lock.write_text(json.dumps(modified))
            with self.assertRaisesRegex(ValueError, "model or prompt"):
                a.audit(folder, "redis", 200000, 3)
        lock.write_text(original)
        with patch.object(a, "load_model", side_effect=AssertionError):
            a.main(["score", *argv])
            a.main(["summarize", str(root)])
            self.assertEqual(len(a.verify(folder, "redis")), len(rows))
            phases = a.budgets(root)
            self.assertNotIn("reset", phases["early"])
            self.assertEqual([p["tests"] for p in phases["early"]["handoff"]["prefixes"]], [1, 2, 3, 4])
            replay = phases["late"]["memory"]
            self.assertEqual(replay["final_success"], 1)
            self.assertEqual([p["tests"] for p in replay["prefixes"]], [1, 2, 2, 2])
            self.assertEqual(replay["prefixes"][1]["delta_vs_current_pp"], [0, 0, 0])
        env = folder / "acceptance" / "environment.json"
        saved = env.read_text()
        env.write_text(json.dumps(json.loads(saved) | {"kernel": "different"}))
        with self.assertRaisesRegex(ValueError, "environment changed: kernel"):
            a.verify(folder, "redis")
        env.write_text(saved)
        windows = folder / "acceptance" / "rows.jsonl"
        archive = windows.read_text()
        first, rest = archive.split("\n", 1)
        windows.write_text(json.dumps(json.loads(first) | {"batch_weight": 999}) + "\n" + rest)
        with self.assertRaisesRegex(ValueError, "schedule or weight"):
            a.verify(folder, "redis")
        windows.write_text(archive)
        result = folder / "results.json"
        data = json.loads(result.read_text())
        data["outcomes"][0]["success"] ^= 1
        data["checksum"] = a.digest(data["outcomes"])
        result.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "acceptance scores"):
            a.verify(folder, "redis")
        report = json.loads((root / "summary.json").read_text())
        self.assertEqual(report["early"]["counts"]["handoff"]["tests"], 4)
        self.assertEqual(report["late"]["counts"]["memory"]["success"], 1)
        self.assertEqual(report["late"]["delta_and_interval_pp"]["handoff-reset"], [0, 0, 0])
