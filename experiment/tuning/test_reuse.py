from types import SimpleNamespace as NS
from unittest import TestCase

from .reuse import ARMS, path, question, rules, score


def table(latencies, tag):
    rows = {}
    for i, latency in enumerate(latencies):
        m = dict(p99_ms=latency, ontime_pct=100, batch_p05=4200,
                 throttled_pct=20, pressure_pct=15)
        trials = [NS(trial=NS(block=b, trial_id=f"{tag}-{i}-{b}", metrics=m,
                              features=dict(service="redis", rate=20000, burst=0))) for b in range(1, 6)]
        rows[i] = NS(metrics=m, samples=trials)
    return rows


class ReuseTest(TestCase):
    def test_only_the_probe_and_allowed_history_are_visible(self):
        src = table([0.79, 0.7, 2, 4], "src")
        a = table([1.9, 1.1, 1.5, 3], "A")
        b = table([1.7, 0.111, 0.222, 0.333], "B")
        for arm, size in zip(ARMS, (0, 5, 5, 10, 10, 10), strict=True):
            q, labels, ev = question(arm, src, a, 0, b[0].samples[0].trial, False)
            self.assertEqual(labels["A01"], "reuse")
            self.assertEqual(len(ev["history"]), size)
            self.assertEqual(ev["probe"], "B-0-1")
            self.assertNotIn("0.111", q)
            self.assertEqual("0.790000" in q, arm == "source")
            self.assertEqual("1.900000" in q, arm not in ("source", "current"))
            self.assertEqual("1.100000" in q, arm in ("pair", "spread", "cpu"))
            self.assertEqual("Individual" in q, arm == "spread")
            self.assertEqual(q.count("20.000000 15.000000"), 3 if arm == "cpu" else 1)
        self.assertEqual(question("current", src, a, 0, b[0].samples[0].trial, True)[1]["A01"], "explore")

    def test_one_or_four_attempts_same_continuation_and_paired_failures(self):
        a = table([2, 0.1, 0.3, 0.2, 3], "A")
        b = table([2, 1, 0.4, 1, 0.01], "B")
        c = table([0.8, 2, 0.4, 0.9, 0.6], "C")
        key = "redis", "R21", 1
        cases = {key: (a, b, 0, 1)}
        choices = {("model", (*key, k), 1): "reuse" for k in ARMS}
        self.assertEqual(path(a, 0), [0, 1, 3, 2])
        self.assertFalse(rules(a, 0, 1, b[0].metrics)["prior_gap"])
        heldout = {"redis": {"R21": c}}
        rows, missing = score(cases, choices, heldout)
        self.assertFalse(missing)
        result = {r["method"]: (r["deploy"], r["trials"], r["success"]) for r in rows}
        self.assertEqual(result["current"], (0, 1, 0))
        self.assertEqual(result["always_explore"], (2, 4, 1))
        choices["model", (*key, "self"), 1] = None
        self.assertEqual(score(cases, choices, heldout), ([], [[*key, ["self"]]]))
