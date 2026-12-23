"""L5 uses the winner chosen by L4 even if the evidence is reordered."""

from unittest import TestCase

from retrieval.tuning import Evidence, SourceSelection

from .tuning import render_history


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

    def test_missing_winner_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "winner"):
            render_history(
                {"A": SourceSelection(winner=1, rows={0: Evidence({}, ())})},
                labels={0: "X", 1: "Y"},
                describe=str,
                values=str,
            )
