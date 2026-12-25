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
        self.clients["a"].complete_text.assert_not_called()
