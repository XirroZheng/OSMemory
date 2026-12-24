"""L5 uses the winner chosen by L4 even if the evidence is reordered."""

from operator import itemgetter
from unittest import TestCase

from memory.trials import ArchivedTrial, Trial
from retrieval.tuning import Evidence, SourceSelection

from .tuning import render_history, render_trials


class RenderTests(TestCase):
    def test_reference_and_audit_are_independent_of_row_order(self):
        rows = {0: Evidence({"loss": 1}, ()), 1: Evidence({"loss": 2}, ())}
        for items in (rows, dict(reversed(rows.items()))):
            text, trace = render_history(
                {"A": SourceSelection(winner=0, rows=items)},
                labels={1: "X", 0: "Y"},
                describe=str,
                values=lambda m, ref: str(m["loss"]) if ref is None else f"{m['loss']} vs {ref['loss']}",
            )
            self.assertEqual(text, "Source A\nX 2 vs 1\n*Y 1")
            self.assertEqual(
                [(e["config"], e["winner"]) for e in trace],
                [(1, False), (0, True)],
            )

    def test_repeat_values_preserve_block_order_and_audit(self):
        samples = tuple(
            ArchivedTrial(
                Trial(f"id-{b}", "A", "min", b, {"rate": 10}, {"key": 0}, {"loss": loss}),
                f"pre-{b}", f"post-{b}",
            )
            for b, loss in enumerate((3, 1, 2), 1)
        )
        selected = {"A": SourceSelection(0, {0: Evidence({"loss": 2}, samples)})}
        args = {"labels": {0: "X"}, "describe": str, "values": lambda m, ref: str(m["loss"])}
        plain, trace = render_history(selected, **args)
        text, repeated = render_history(selected, **args, repeat_value=lambda m: f"{m['loss']:.1f}")
        self.assertEqual(plain, "Source A\n*X 2")
        self.assertEqual(text, plain + " 3.0 1.0 2.0")
        self.assertEqual(trace, repeated)
        self.assertEqual(trace[0]["trials"], ["id-1", "id-2", "id-3"])

    def test_missing_winner_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "winner"):
            render_history(
                {"A": SourceSelection(winner=1, rows={0: Evidence({}, ())})},
                labels={0: "X", 1: "Y"},
                describe=str,
                values=str,
            )

    def test_trial_order_and_separate_audit(self):
        rows = [
            ArchivedTrial(
                Trial(f"id-{i}", "T", "min", i, {"rate": 10}, {"key": i}, {"loss": i * 2}),
                f"pre-{i}", f"post-{i}",
            )
            for i in (1, 2)
        ]

        def render(trials):
            return render_trials(
                trials, labels={2: "A01", 1: "A02"}, config_key=itemgetter("key"),
                values=lambda m: str(m["loss"]),
            )

        self.assertEqual(render([]), ("", []))
        text, trace = render(rows)
        self.assertEqual(text, "A02 2\nA01 4")
        self.assertEqual(trace, [
            {"trial": f"id-{i}", "snapshots": [f"pre-{i}", f"post-{i}"], "config": i}
            for i in (1, 2)
        ])
        with self.assertRaises(ValueError):
            render(rows * 2)
