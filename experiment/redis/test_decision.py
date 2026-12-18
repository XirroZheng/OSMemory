"""Blinding, provenance and paired comparisons for the Redis tuning experiment."""

import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from client.chat import ModelError
from memory.trials import ArchivedTrial

from . import decision
from .decision import BASE, MODES, dataset_id, load_tables, plans, run_round
from .measure import (
    FIELDS,
    GRID,
    METRICS,
    REF,
    TEST,
    TRAIN,
    check_settings,
    jobs,
    trial_digest,
    trial_result,
)
from .scoring import answer, best, evaluate, paired_results


def row(task, i, b):
    period, weight = GRID[i]
    return {
        "trial": f"private-{task}-{i}-{b}",
        "workload": task,
        "rate": {1: 120000, 2: 120000, 3: 192000, 4: 192000, 5: 156000, 6: 156000}[int(task[1])],
        "burst": task in ("R2", "R4", "R6"),
        "config": i,
        "settings": {"cpu.max": f"{600 * period} {1000 * period}", "cpu.weight": str(weight)},
        "block": b,
        "p99": 1 + abs(i - (int(task[1]) - 1) * 2),
        "late": 0,
        "n": 1000,
        "progress": [4000] * 20,
        "redis": {"nr_periods": 100, "nr_throttled": 50, "psi_usec": 1000000},
        "endpoints": ["2026-01-01T00:00:00+00:00", "2026-01-01T00:00:02+00:00"],
    }


class MeasurementTests(TestCase):
    def test_design(self):
        matrix = list(jobs("matrix", 240000, 11))
        self.assertEqual(len(set(matrix)), 216)
        self.assertEqual(sorted(matrix), sorted(jobs("matrix", 240000, 13)))
        self.assertNotEqual(matrix, list(jobs("matrix", 240000, 13)))
        profile = list(jobs("profile", 240000, 17))
        self.assertEqual(len(profile), 6)
        self.assertEqual(profile[-1], (0, "R6", 156000, 1, REF))
        self.assertEqual(GRID[REF], (50, 100))
        sample = trial_result(row("R1", 0, 1))
        self.assertEqual([sample.metrics[k] for k in METRICS], [1, 100, 4000, 50, 50])

    def test_readback_and_invalid_measurements(self):
        raw = row("R1", REF, 1)
        ctx = {
            "records": [
                {
                    "target": {"locator": {"path": "/unit/redis"}},
                    "parameter_id": key,
                    "value": value,
                }
                for key, value in zip(FIELDS[:2], raw["settings"].values(), strict=True)
            ]
        }
        check_settings(ctx, raw["settings"])
        ctx["records"][0]["value"] = "max 100000"
        with self.assertRaises(ValueError):
            check_settings(ctx, raw["settings"])
        for changes in ({"config": 2}, {"p99": 0}, {"n": 0}, {"late": 1001}, {"progress": []}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                trial_result({**raw, **changes})


class BlindTest(TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.grid = [
            row(w, i, b) for w in TRAIN + TEST for i in range(len(GRID)) for b in (1, 2, 3)
        ]
        self.profiles = [row(w, REF, 0) for w in TRAIN + TEST]

        def trials(reader, *, experiment, workloads, objective):
            stage = reader._root.parent.name
            rows = {
                "matrix": self.grid,
                "profile": self.profiles,
            }[stage]
            return [
                ArchivedTrial(trial_result(r), "secret-pre", "secret-post")
                for r in rows
                if r["workload"] in workloads
            ]

        self.enterContext(patch.object(decision.MemoryReader, "trials", trials))
        for seed, stage in enumerate(("matrix", "profile")):
            root = self.data / stage
            root.mkdir()
            reader = decision.MemoryReader(root / "memory")
            env = {
                "stage": stage,
                "cap": 240000,
                "seconds": 4,
                "warm": 1,
                "boot": "b",
                "kernel": "k",
                "git": "rev",
                "status": "",
                "python": "3.12",
                "sha256": {},
                "seed": seed,
            }
            env["trials"] = {
                w: trial_digest(reader.trials(experiment="redis", workloads=[w], objective="p99"))
                for w in TRAIN + TEST
            }
            (root / "environment.json").write_text(json.dumps(env))

    def test_target_grid_cannot_change_prompt(self):
        def draw():
            return plans(self.data, ["R1"], BASE, [11])

        original = draw()
        self.grid[0]["p99"] = 9999
        self.assertEqual(draw(), original)
        with self.assertRaisesRegex(ValueError, "results changed"):
            load_tables(self.data, "matrix", ["R1"])
        self.grid = [r for r in self.grid if r["workload"] != "R1"]
        self.assertEqual(draw(), original)
        with self.assertRaises(ValueError):
            load_tables(self.data, "matrix", ["R1"])

    def test_equal_budget_and_only_hide_nonwinner_scores(self):
        for task in ("R1", *TEST):
            items = {p["mode"]: p for p in plans(self.data, [task], MODES, [11])}
            n = 3 if task == "R1" else 4
            cross = items["cross"]
            masked = items["cross_masked"]
            for mode, count in zip(MODES, (0, 1, 2, 2, 2, 12, 2, 2), strict=True):
                item = items[mode]
                self.assertEqual(len(item["evidence"]), count * n)
                self.assertEqual(item["mapping"], cross["mapping"])
                self.assertNotRegex(item["prompt"], "private|secret|R[1-6]")
                if count:
                    self.assertEqual({e["source"] for e in item["evidence"]}, set(TRAIN) - {task})
            self.assertEqual(
                masked["evidence"], [dict(e, hidden=not e["winner"]) for e in cross["evidence"]]
            )
            self.assertNotEqual(cross["evidence"], items["top2"]["evidence"])
            changes = [
                (a, b)
                for a, b in zip(
                    cross["prompt"].splitlines(), masked["prompt"].splitlines(), strict=True
                )
                if a != b
            ]
            self.assertEqual(len(changes), n)
            for a, b in changes:
                self.assertEqual(b, a[0] + " ? ? ?")
            for e in cross["evidence"]:
                self.assertEqual(len(e["snapshots"]), 3)

    def test_common_hides_only_shared_nonwinner_and_ignores_target(self):
        def draw():
            return {
                p["mode"]: p for p in plans(self.data, ["R2"], ["common", "common_masked"], [23])
            }

        items = draw()
        self.grid = [r for r in self.grid if r["workload"] != "R2"]
        self.assertEqual(items, draw())
        full, masked = items["common"], items["common_masked"]
        self.assertEqual(len(full["evidence"]), 6)
        champs = {e["config"] for e in full["evidence"] if e["winner"]}
        other = {e["config"] for e in full["evidence"] if not e["winner"]}
        self.assertEqual(len(other), 1)
        self.assertFalse(other & champs)
        self.assertEqual(
            masked["evidence"],
            [dict(e, hidden=not e["winner"]) for e in full["evidence"]],
        )
        self.assertEqual(masked["mapping"], full["mapping"])
        changes = [
            (a, b)
            for a, b in zip(full["prompt"].splitlines(), masked["prompt"].splitlines(), strict=True)
            if a != b
        ]
        self.assertEqual(len(changes), 3)
        for a, b in changes:
            self.assertEqual(b, a[0] + " ? ? ?")

    def test_dataset_freezes_target_without_exposing_it(self):
        before = dataset_id(self.data)
        path = self.data / "matrix" / "environment.json"
        env = json.loads(path.read_text())
        env["trials"]["R6"] = "other"
        path.write_text(json.dumps(env))
        self.assertNotEqual(before, dataset_id(self.data))
        for key in ("seconds", "warm", "git", "boot", "sha256"):
            path.write_text(json.dumps({**env, key: "changed"}))
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                dataset_id(self.data)

    def test_one_round_and_offline_scoring(self):
        args = ["decide", "infer", str(self.data), "--tasks", "R6", "--seeds", "11"]
        client = Mock(model="m", reasoning_effort="high")
        client.complete_text.return_value = {
            "model": "v",
            "raw": "A",
            "finish": "stop",
            "usage": {},
        }
        with (
            patch.object(decision.ChatCompletions, "from_profile", return_value=client) as load,
            patch("sys.stdout", new=StringIO()),
        ):
            with patch("sys.argv", args + ["--expected-model", "v"]):
                decision.main()
                decision.main()
            self.assertEqual(client.complete_text.call_count, len(BASE))
            with (
                patch("sys.argv", args + ["--expected-model", "other"]),
                self.assertRaises(ValueError),
            ):
                decision.main()
            load.reset_mock()
            with patch("sys.argv", ["decide", "score", *args[2:]]):
                decision.main()
            load.assert_not_called()
        self.assertEqual(len((self.data / "study.csv").read_text().splitlines()), 1 + len(BASE) + 3)

    def test_resume_checks_plan_and_keeps_failures_as_missing(self):
        path = self.data / "run.jsonl"
        plan = plans(self.data, ["R1"], ["none", "winner"], [11])
        client = Mock()
        client.complete_text.side_effect = [ModelError("timeout"), KeyboardInterrupt]
        request = {"expected_model": "m", "stream": True, "timeout": 3}
        with self.assertRaises(KeyboardInterrupt):
            run_round(path, "dataset", plan, client=client, request=request)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            run_round(path, "dataset", plan)
        with self.assertRaisesRegex(ValueError, "changed"):
            run_round(path, "other", plan)
        with self.assertRaisesRegex(ValueError, "changed"):
            run_round(path, "dataset", plan[::-1])
        client.complete_text.side_effect = [
            {"model": "m", "raw": "B", "finish": "stop", "usage": {}}
        ]
        run_round(path, "dataset", plan, client=client, request=request)
        first, last = run_round(path, "dataset", plan)
        self.assertEqual(first["error"], "timeout")
        self.assertIsNone(first["config"])
        self.assertEqual(last["config"], plan[1]["mapping"]["B"])
        lines = path.read_text().splitlines()
        lines[1] = lines[2]
        path.write_text("\n".join(lines))
        with self.assertRaisesRegex(ValueError, "unexpected"):
            run_round(path, "dataset", plan)

    def test_infeasible_and_missing_answers(self):
        item = {"config": None, "seed": 11, "mode": "winner", "task": "R1", "error": "timeout"}
        tables = load_tables(self.data, "matrix", ["R1"])
        result = evaluate(tables, [item])[0]
        for key in ("config", "feasible", "p99", "regret"):
            self.assertIsNone(result[key])
        t = tables["R1"]
        t[0].metrics["batch_p05"] = 3499
        t[1].metrics["ontime_pct"] = 98
        self.assertEqual(best(t), 2)
        for e in t.values():
            e.metrics["batch_p05"] = 3499
        result = evaluate(tables, [dict(item, config=REF, error=None)])[0]
        self.assertFalse(result["feasible"])
        for key in ("oracle", "opt_ms", "regret"):
            self.assertIsNone(result[key])


class ScoringTests(TestCase):
    def test_decode_only_verified_finished_answer(self):
        reply = {"model": "m-1", "raw": " A\n", "finish": "stop", "config": 10}
        self.assertEqual(answer(reply, {"A": 0}, "m-1"), (0, None))
        for change, reason in (
            ({"model": "m"}, "unverified_model"),
            ({"finish": "length"}, "invalid_choice"),
            ({"raw": "AA"}, "invalid_choice"),
        ):
            self.assertEqual(answer({**reply, **change}, {"A": 0}, "m-1"), (None, reason))

    def test_pairing_excludes_missing_and_weights_tasks_equally(self):
        def pair(task, seed, regret, config=2, feasible=True):
            row = {"task": task, "seed": seed, "config": 3, "feasible": True, "regret": 10}
            return [
                dict(row, mode="common", config=config, feasible=feasible, regret=regret),
                dict(row, mode="common_masked"),
            ]

        rows = pair("R1", 11, 0) + pair("R1", 23, 0) + pair("R2", 11, 30)
        rows += pair("R2", 23, None, feasible=False) + pair("R2", 37, None, None, None)
        [result] = paired_results(rows[::-1])
        self.assertEqual(result["answered"], 4)
        self.assertEqual(result["both_feasible"], 3)
        self.assertEqual(result["tasks"], 2)
        self.assertEqual((result["wins"], result["losses"]), (2, 1))
        self.assertEqual(result["delta_pp"], 5)
        [empty] = paired_results(rows[-2:])
        self.assertEqual(empty["answered"], 0)
        self.assertIsNone(empty["delta_pp"])
        with self.assertRaises(ValueError):
            list(paired_results(rows[:-1]))
