"""Blinding, provenance and paired comparisons for the Redis tuning experiment."""

import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from memory.trials import ArchivedTrial

from . import decision
from .decision import BASE, TEST, TRAIN, best, checked, evaluate, job, load_tables, plans
from .measure import FIELDS, GRID, METRICS, REF, check_settings, jobs, trial_result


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
        self.assertEqual(len(list(jobs("pilot", 240000, 2))), 20)
        self.assertEqual(len(list(jobs("matrix", 240000, 3))), 144)
        self.assertEqual(
            list(jobs("midprofile", 240000, 1)),
            [(0, "R5", 156000, 0, REF), (0, "R6", 156000, 1, REF)],
        )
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
        self.data = Path("fixtures")
        self.grid = [row(w, i, b) for w in TRAIN for i in range(len(GRID)) for b in (1, 2, 3)]
        self.profiles = [row(w, REF, 0) for w in TRAIN + TEST]

        def trials(reader, *, experiment, workloads, objective):
            stage = reader._root.parent.name
            rows = {
                "matrix": self.grid,
                "profile": self.profiles[:4],
                "midprofile": self.profiles[4:],
            }[stage]
            return [
                ArchivedTrial(trial_result(r), "secret-pre", "secret-post")
                for r in rows
                if r["workload"] in workloads
            ]

        self.enterContext(patch.object(decision.MemoryReader, "trials", trials))

    def test_target_grid_cannot_change_prompt(self):
        def draw():
            return plans(self.data, ["R1"], BASE, [11])

        original = draw()
        self.grid[0]["p99"] = 9999
        self.assertEqual(draw(), original)
        self.grid = [r for r in self.grid if r["workload"] != "R1"]
        self.assertEqual(draw(), original)
        with self.assertRaises(ValueError):
            load_tables(self.data, "matrix", ["R1"])

    def test_equal_budget_and_only_hide_nonwinner_scores(self):
        for task in ("R1", *TEST):
            items = {p["mode"]: p for p in plans(self.data, [task], BASE, [11])}
            n = 3 if task == "R1" else 4
            cross = items["cross"]
            masked = items["cross_masked"]
            for mode, count in zip(BASE, (0, 1, 2, 2, 2, 12), strict=True):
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

    def test_offline_profile_check_includes_retries(self):
        initial = {"requested_model": "m", "reasoning_effort": "high", "model": "m-1", "stream": True}
        decision.check_model([initial, dict(initial, error="timeout", model="m"), initial])
        for bad in (
            dict(initial, requested_model="other"),
            dict(initial, model="m-2"),
            dict(initial, model=None),
            dict(initial, stream=False),
            dict(initial, reasoning_effort=None),
            {},
            {"requested_model": "m"},
        ):
            with self.assertRaises(ValueError):
                decision.check_model([initial, bad])
        with self.assertRaises(ValueError):
            decision.check_model([initial], ("m", "low", True))

    def test_matching_prompts_have_independent_jobs_and_verified_provenance(self):
        for r in self.grid:
            r["p99"] = r["config"] + 1
        pair = plans(self.data, ["R1"], ["cross", "top2"], [11])
        self.assertEqual(pair[0]["sha"], pair[1]["sha"])
        planned = {job(p): p for p in pair}
        saved = json.loads(json.dumps([dict(p, config=1) for p in pair]))
        self.assertEqual(len(checked(saved, planned)), 2)
        with self.assertRaises(ValueError):
            checked(saved + saved[:1], planned)
        saved[0]["evidence"][0]["trials"][0] = "changed"
        with self.assertRaises(ValueError):
            checked(saved, planned)

    def test_pairing_uses_the_same_seed_and_excludes_infeasible_latency(self):
        def score(mode, seed, p99, feasible=1, fallback=0):
            return {
                "task": "R2",
                "mode": mode,
                "seed": seed,
                "p99": p99,
                "feasible": feasible,
                "fallback": fallback,
            }

        scores = [
            score("top2", 37, 1, feasible=0),
            score("cross", 11, 5),
            score("cross", 23, 3),
            score("cross", 37, 4, fallback=1),
            score("top2", 23, 3),
            score("top2", 11, 7),
        ]
        self.assertEqual(
            list(decision.paired_results(scores)),
            [
                {
                    "task": "R2",
                    "control": "top2",
                    "pairs": 3,
                    "cross_feasible": 3,
                    "control_feasible": 2,
                    "wins": 1,
                    "ties": 1,
                    "losses": 0,
                    "with_fallback": 1,
                }
            ],
        )

    def test_common_comparison_uses_its_own_control(self):
        item = {"task": "R6", "seed": 11, "feasible": 1, "fallback": 0}
        scores = [
            dict(item, mode="common", p99=2),
            dict(item, mode="common_masked", p99=3),
            dict(item, mode="cross", p99=4),
        ]
        [result] = decision.paired_results(scores)
        self.assertEqual(result["control"], "common_masked")
        self.assertEqual((result["common_feasible"], result["wins"]), (1, 1))

    def test_timeout_and_infeasible_choices(self):
        item = {"config": None, "seed": 11, "mode": "winner", "task": "R1", "seconds": 270}
        tables = load_tables(self.data, "matrix", ["R1"])
        result = evaluate(tables, [item])[0]
        self.assertEqual((result["config"], result["fallback"], result["tokens"]), (REF, 1, None))
        self.assertEqual(result["regret"], 500)
        t = tables["R1"]
        t[0].metrics["batch_p05"] = 3499
        t[1].metrics["ontime_pct"] = 98
        self.assertEqual(best(t), 2)
        for e in t.values():
            e.metrics["batch_p05"] = 3499
        result = evaluate(tables, [item])[0]
        self.assertEqual(result["feasible"], 0)
        for key in ("oracle", "opt_ms", "regret"):
            self.assertIsNone(result[key])
