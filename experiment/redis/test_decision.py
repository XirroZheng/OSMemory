import unittest

from .decision import TRAIN, best, history, metrics, plans, rank, table
from .measure import GRID, REF, jobs


def build(task, i, b):
    return {
        "workload": task,
        "rate": 100000 if task in ("R1", "R2") else 200000,
        "burst": task in ("R2", "R4"),
        "config": i,
        "block": b,
        "p99": 1 + i,
        "late": 0,
        "n": 1000,
        "progress": [4000] * 20,
        "redis": {"nr_periods": 100, "nr_throttled": 50, "psi_usec": 1000000},
        "endpoints": ["2026-01-01T00:00:00+00:00", "2026-01-01T00:00:02+00:00"],
    }


class BlindTest(unittest.TestCase):
    def setUp(self):
        self.rows = [build(task, i, b) for task in TRAIN for i in range(12) for b in [1, 2, 3]]
        self.profiles = {w: build(w, REF, 0) for w in TRAIN}

    def test_design(self):
        self.assertEqual(len(list(jobs("pilot", 240000, 2))), 20)
        self.assertEqual(len(list(jobs("matrix", 240000, 3))), 144)
        self.assertEqual(GRID[REF], (50, 100))
        self.assertEqual(metrics(self.rows[0]), (1, 100, 4000, 50, 50))

    def test_blind(self):
        def draw():
            return plans(self.profiles, self.rows, ["R1"], ["full", "kernel", "masked"], [11])

        original = draw()
        self.rows = [r for r in self.rows if r["workload"] != "R1"]
        self.assertEqual(draw(), original)
        self.assertNotIn("R1", history(self.rows, "R1"))
        with self.assertRaises(ValueError):
            table(self.rows, "R1")
        self.assertEqual(len({str(r["mapping"]) for r in original}), 1)
        p = {r["mode"]: r["prompt"].splitlines() for r in original}
        self.assertEqual(sum("?" in s and not s.startswith("History") for s in p["masked"]), 33)
        for a, b in zip(p["full"], p["masked"], strict=True):
            if a != b:
                self.assertEqual(b, a[0] + " ? ? ?")

    def test_feasibility(self):
        self.assertEqual(best([[3, 100, 3499], [2, 98, 4000], [4, 99, 3500]]), 2)
        self.assertEqual(rank([4, 99, 3500]), (0, 4))
        self.rows.pop()
        with self.assertRaises(ValueError):
            table(self.rows, "R4")

    def test_midpoint_sources(self):
        self.profiles["R5"] = build("R5", REF, 0)
        planned = plans(self.profiles, self.rows, ["R5"], ["top3", "full"], [37])
        for p in planned:
            self.assertEqual(p["prompt"].count("Source "), 4)
            self.assertEqual(sum(s.startswith("*") for s in p["prompt"].splitlines()), 4)
            self.assertEqual(
                len(p["prompt"].splitlines()), 11 + (12 if p["mode"] == "top3" else 48)
            )

    def test_timeout_fallback(self):
        from .decision import evaluate

        item = {"config": None, "seed": 11, "mode": "winner", "task": "R1", "seconds": 270}
        result = evaluate(self.rows, [item])[0]
        self.assertEqual((result["config"], result["fallback"], result["tokens"]), (REF, 1, None))
        self.assertEqual(result["regret"], 500)
