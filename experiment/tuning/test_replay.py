"""Matched, isolated re-decisions on the exact same prompts."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from .replay import PASSES, run


def client(name, choice):
    model = Mock(model=name, protocol="chat_completions", endpoint_sha256="host", reasoning_effort=None)
    model.complete_text.return_value = {"model": name, "raw": choice, "usage": {}, "finish": "stop"}
    return model


class ReplayTests(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.queries = {
            ("redis", 1, "R31", a): (a, {"A01": 0, "A02": 1}, {}) for a in ("current", "repeat")
        }
        self.clients = {"a": client("first", "A01"), "b": client("second", "A02")}

    def test_repeat_same_prompts_without_cross_model_or_cross_arm_effects(self):
        selected = run(self.folder, self.queries, self.clients, workers=2)
        self.assertEqual(len(selected), len(PASSES) * 4)
        for (profile, _, _), pick in selected.items():
            self.assertEqual(pick, int(profile == "b"))
        self.assertEqual(run(self.folder, self.queries), selected)
        self.assertEqual(run(self.folder, self.queries, self.clients), selected)
        for model in self.clients.values():
            prompts = [x.args[0] for x in model.complete_text.call_args_list]
            self.assertCountEqual(prompts, ["current", "repeat"] * 3)
        self.queries.popitem()
        with self.assertRaisesRegex(ValueError, "changed"):
            run(self.folder, self.queries)

    def test_mixed_protocols_rejected_before_call(self):
        self.clients["a"].protocol = "responses"
        with self.assertRaisesRegex(ValueError, "common protocol"):
            run(self.folder, self.queries, self.clients)
        self.clients["b"].protocol = "responses"
        with self.assertRaisesRegex(ValueError, "Chat Completions"):
            run(self.folder, self.queries, self.clients)
        self.clients["a"].complete_text.assert_not_called()

    def test_instability_is_not_a_response_to_history(self):
        from .replay import disagreement

        self.assertEqual(disagreement([1, 1, 1]), 0)
        self.assertEqual(disagreement([1, 2, 1]), 2 / 3)
        self.assertEqual(disagreement([1, 2, 1], [1, 1, 2]), 4 / 9)

    def test_effect_keeps_repeated_decisions_paired(self):
        from .replay import ARMS, SERVICES, TEST, summary

        rows = [
            {
                "service": s,
                "task": t,
                "profile": p,
                "seed": b,
                "pass": i,
                "arm": a,
                "current": 1,
                "history": 2,
                "choice": 2 if p == "a" and a == "repeat" else 1,
                "error": int(not (p == "a" and a == "repeat")),
            }
            for s in SERVICES
            for t in TEST
            for p in ("a", "b")
            for b in (1, 2)
            for i in PASSES
            for a in ARMS
        ]
        result = summary(rows)
        self.assertEqual(result["a-b"], [100, 100, 100])
        self.assertEqual(result["a/repeat"]["excess"], 1)
        self.assertEqual(result["b/repeat"]["gain_pp"], [0, 0, 0])
        self.assertEqual(result["a/repeat"]["follow_history"], 108)
        rows[0]["choice"] = None
        rows[0]["error"] = None
        result = summary(rows)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["a/current"]["errors"], 107)
        self.assertEqual(result["a/current"]["error_pct"], 100)
        self.assertEqual(result["a/repeat"]["gain_pp"], [100, 100, 100])
        self.assertEqual(result["a/repeat"]["missing_bounds_pp"], [99.07, 100])
        rows[len(ARMS)]["choice"] = None
        self.assertTrue(summary(rows)["insufficient_repeats"])
