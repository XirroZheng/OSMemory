import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from . import adaptive as ad
from .online import menu_labels, model_request
from .test_replay import client
from .test_reuse import table


class AdaptiveTest(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.key = ("redis", "R21", 2)
        self.a = table([3, 2, 1] + [4] * 33, "A")
        self.b = table([2, 1, 1, 3] + [0.123456] * 32, "B")
        self.case = self.a, self.b
        self.labels = menu_labels(f"{ad.SEED}-redis-R21-2")

    def plan(self, *ids):
        text = ",".join("A00" if i == ad.STOP else self.labels[i] for i in ids)
        return dict(raw="FINAL=" + text, model="m", finish="stop")

    def test_nested_history_and_only_revealed_feedback(self):
        seen = {i: ad.reuse.sample(self.b[i], 2) for i in (0, 1)}
        for method, count in zip(ad.MODELS, (0, 1, 2, 36, 36), strict=True):
            prompt, allowed, ev = ad.question(method, self.labels, self.a, seen)
            self.assertEqual(len(ev["history"]), count * 5)
            self.assertEqual(ev["measured"], ["B-0-2", "B-1-2"])
            self.assertNotIn("0.123456", prompt)
            self.assertEqual(set(allowed.values()), {ad.STOP} | set(range(2, 36)))
            if method == "pair":
                self.assertEqual(ev["history"][5], "A-2-1")

    def test_next_action_retry_and_stop_use_only_own_feedback(self):
        model = client("m", "A00")
        model.complete_text.side_effect = [
            self.plan(1, 1, 3), self.plan(1, 2, 3), self.plan(ad.STOP)
        ]
        t = ad.trajectory(self.key, self.case, "pair", self.folder, model_request(model), model)
        self.assertEqual((t["tried"], t["reason"]), ([ad.REF, 1], "stop"))
        self.assertEqual(model.complete_text.call_count, 3)
        seen = json.loads((self.folder / "redis-R21-2-pair-2.json").read_text())["evidence"]
        self.assertEqual(seen["measured"], [f"B-{ad.REF}-2", "B-1-2"])
        self.assertEqual(seen["remaining"], [2, 3])
        self.assertEqual(t, ad.trajectory(self.key, self.case, "pair", self.folder, model_request(model)))
        self.assertEqual(model.complete_text.call_count, 3)

    def test_timeout_and_equal_counts_do_not_peek_at_future_deployment(self):
        t = dict(tried=[0, 2, 1, 3], costs=[1, 6, 2], block=2)
        result = ad.evaluate(t, self.case, self.a)
        self.assertEqual([result[k]["n"] for k in ("s12", "s18", "s22", "s30")], [2, 2, 2, 3])
        self.assertEqual(result["n1"]["deploy"], 0)
        self.assertEqual(result["n4"]["deploy"], 2)  # tied B, first tested wins
        self.assertEqual(ad.budgets([0, 1], [2, 70], window=5)["s12"], 2)
        self.assertEqual(ad.budgets([0], [70])["n4"], 1)

    def test_full_path_and_failed_response_preserve_prefix(self):
        model = client("m", "bad")
        spec = model_request(model)
        t = ad.trajectory(self.key, self.case, "self", self.folder, spec, model)
        self.assertEqual((t["reason"], t["tried"]), ("failed", [ad.REF]))
        model.complete_text.side_effect = [
            self.plan(1, 2, 3), self.plan(4, 2), self.plan(3)]
        t = ad.trajectory(self.key, self.case, "current", self.folder, spec, model)
        self.assertEqual((t["reason"], t["tried"]), ("limit", [ad.REF, 1, 4, 3]))
        self.assertEqual(len(t["logs"]), 3)
        self.assertEqual(t["plans"], [[1, 2, 3], [4, 2], [3]])
        query = model.complete_text.call_args.args[0]
        self.assertIn("Previous unexecuted plan: " + self.labels[2], query)
        self.assertNotIn("Past same workload", query)

    def test_reject_illegal_and_incomplete_plans(self):
        seen = {ad.REF: ad.reuse.sample(self.b[ad.REF], 2)}
        _, allowed, _ = ad.question("current", self.labels, None, seen)
        for ids in [(1, 1, 3), (1, 2), (1, 2, 3, 4), (ad.STOP, 2, 3), (1, ad.REF, 3)]:
            self.assertEqual(ad.parse_plan(allowed, self.plan(*ids), "m"), (None, "invalid_choice"))
        self.assertEqual(ad.parse_plan(allowed, self.plan(1, 2, 3), "m"), ([1, 2, 3], None))
        self.assertEqual(ad.parse_plan(allowed, self.plan(ad.STOP), "m"), ([ad.STOP], None))
        self.assertEqual(ad.parse_plan(allowed, self.plan(1, 2, 3), "x"), (None, "unverified_model"))

    def test_bo_has_no_prior_and_direct_has_no_plan(self):
        observed = {ad.REF: self.b[ad.REF].metrics}
        self.assertEqual(ad.baseline("bo", None, observed), ad.bayes.choose(observed))
        m = client("m", "A00")
        m.complete_text.side_effect = [self.plan(1), self.plan(ad.STOP)]
        t = ad.trajectory(self.key, self.case, "direct", self.folder, model_request(m), m)
        self.assertEqual(t["tried"], [ad.REF, 1])
        self.assertEqual(t["plans"], [])
        self.assertNotIn("Previous unexecuted", m.complete_text.call_args.args[0])
        self.assertIn("Remaining past settings:", m.complete_text.call_args.args[0])

    def test_seal_and_audit_without_network(self):
        model = client("m", "A00")
        cases = {self.key: self.case}
        traces = ad.run(self.folder, cases, {}, model)
        self.assertEqual(len(traces), len(ad.MODELS + ad.RULES))
        self.assertEqual(model.complete_text.call_count, len(ad.MODELS))
        self.assertEqual(traces, ad.run(self.folder, cases, {}))
        with self.assertRaisesRegex(ValueError, "changed"):
            ad.run(self.folder, cases, {"other": []}, model)
        f = self.folder / "redis-R21-2-pair-1.json"
        record = json.loads(f.read_text())
        record["attempts"][0]["reply"]["seconds"] += 1
        f.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "lock"):
            ad.run(self.folder, cases, {})
