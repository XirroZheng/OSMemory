"""L4 groups repeated windows and spends a separate row budget for each source."""

from dataclasses import replace
from operator import itemgetter
from unittest import TestCase

from memory.trials import ArchivedTrial, Trial

from .tuning import Evidence, aggregate, select, select_shift


def sample(block, latency, throughput):
    trial = Trial(
        f"trial-{block}",
        "A",
        "service",
        block,
        {"rate": 100},
        {"period": 10},
        {"latency": latency, "throughput": throughput},
    )
    return ArchivedTrial(trial, f"pre-{block}", f"post-{block}")


def grouped(rows, blocks=(1, 2, 3)):
    return aggregate(rows, config_key=itemgetter("period"), blocks=blocks)


class AggregationTests(TestCase):
    def setUp(self):
        self.rows = [sample(3, 80, 40), sample(1, 5, 200), sample(2, 1, 90)]

    def test_independent_medians_preserve_ordered_provenance(self):
        evidence = grouped(self.rows)["A"][10]
        self.assertEqual(evidence.metrics, {"latency": 5, "throughput": 90})
        self.assertEqual(evidence.samples, (self.rows[1], self.rows[2], self.rows[0]))

    def test_missing_and_duplicate_measurements(self):
        for rows in (self.rows[:2], [*self.rows[:2], self.rows[0]]):
            with self.assertRaises(ValueError):
                grouped(rows)

    def test_invalid_block_specification(self):
        for blocks in ([], [1, 1], [True], [-1], [1.0]):
            with self.subTest(blocks=blocks), self.assertRaises(ValueError):
                grouped([], blocks)

    def test_inconsistent_repeats(self):
        for changes in (
            {"features": {"rate": 101}},
            {"objective": "other"},
            {"metrics": {"latency": 5}},
            {"settings": {"period": 10, "weight": 20}},
        ):
            row = self.rows[0]
            modified = replace(row, trial=replace(row.trial, **changes))
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                grouped([modified, *self.rows[1:]])

    def test_shared_config_id_requires_same_settings_across_workloads(self):
        row = self.rows[0]
        other = replace(
            row.trial,
            trial_id="other",
            workload="B",
            settings={"period": 10, "weight": 20},
        )
        with self.assertRaises(ValueError):
            grouped([row, ArchivedTrial(other, "pre", "post")], [3])


def table(scores):
    return {key: Evidence({"loss": loss}, ()) for key, loss in scores.items()}


def choose(tables, sources, *, limit=2):
    return select(tables, target="T", sources=sources, rank=itemgetter("loss"), limit=limit)


class SelectionTests(TestCase):
    def test_local_ranking_budget_and_ties(self):
        tables = {"A": table({3: 9, 2: 9, 1: 1}), "B": table({4: 3})}
        for limit in (1, 2, 4):
            selected = choose(tables, ["B", "A"], limit=limit)
            self.assertEqual(list(selected), ["B", "A"])
            self.assertEqual(selected["A"].winner, 1)
            self.assertEqual(list(selected["A"].rows), [1, 2, 3][:limit])
            self.assertIs(selected["B"].rows[4], tables["B"][4])

    def test_invalid_sources_or_budget(self):
        tables = {"A": table({1: 3})}
        for sources in ([], ["A", "A"], ["A", "T"]):
            with self.assertRaises(ValueError):
                choose(tables, sources)
        with self.assertRaises(ValueError):
            choose({**tables, "T": table({1: 4})}, ["A", "T"])
        with self.assertRaises(ValueError):
            choose({"A": {}}, ["A"])
        for limit in (True, 0, -1, 1.5):
            with self.assertRaises(ValueError):
                choose(tables, ["A"], limit=limit)


class ShiftTests(TestCase):
    def setUp(self):
        self.tables = {
            "A": table({0: 1, 1: 2, 2: 3, 3: 4}),
            "B": table({0: 4, 1: 3, 2: 1, 3: 2}),
            "C": table({0: 1, 1: 2, 2: 3, 3: 4}),
            "D": table({0: 3, 1: 4, 2: 1, 3: 2}),
        }
        self.pairs = [("A", "B"), ("C", "D")]
        self.order = choose(self.tables, ["D", "A", "C", "B"], limit=4)

    def test_winners_excluded_and_direction_matters(self):
        for pairs, extra in ((self.pairs, 3), ([(b, a) for a, b in self.pairs], 1)):
            result = select_shift(self.order, pairs=pairs, feasible=lambda m: True)
            self.assertEqual(list(result), list(self.order))
            for name, source in result.items():
                self.assertEqual(list(source.rows), [self.order[name].winner, extra])
                self.assertIs(source.rows[extra], self.tables[name][extra])

    def test_exclude_previously_tried_candidate_without_changing_ranks(self):
        result = select_shift(self.order, pairs=self.pairs, feasible=lambda m: True, exclude={3})
        for source in result.values():
            self.assertEqual(set(source.rows), {source.winner, 1})

    def test_reject_infeasible_candidate_and_broken_pairing(self):
        self.tables["A"][3].metrics["bad"] = True
        result = select_shift(self.order, pairs=self.pairs, feasible=lambda m: not m.get("bad"))
        self.assertTrue(all(3 not in source.rows for source in result.values()))
        for pairs in ([], [("A", "B")], [("A", "B"), ("B", "C")]):
            with self.assertRaisesRegex(ValueError, "pair"):
                select_shift(self.order, pairs=pairs, feasible=lambda m: True)

    def test_alternative_excludes_best_gain_winners_infeasible_and_start(self):
        tables = {
            "A": table({9: 1, 5: 2, 3: 3, 7: 4, 8: 5, 6: 6, 4: 7}),
            "B": table({5: 1, 4: 2, 6: 3, 8: 4, 7: 5, 3: 6, 9: 7}),
        }
        tables["B"][6].metrics["bad"] = True

        def choose_other(keys):
            self.assertEqual(keys, [3, 7])
            return keys[-1]

        for order in (["A", "B"], ["B", "A"]):
            ranked = choose(tables, order, limit=7)
            options = {"pairs": [("A", "B")], "feasible": lambda m: not m.get("bad"), "exclude": {8}}
            selected = select_shift(ranked, **options)
            control = select_shift(ranked, choose_alternative=choose_other, **options)
            for w, source in ranked.items():
                self.assertEqual(list(selected[w].rows), [source.winner, 4])
                self.assertEqual(list(control[w].rows), [source.winner, 7])
                self.assertIs(control[w].rows[7], tables[w][7])
            with self.assertRaisesRegex(ValueError, "alternative"):
                select_shift(ranked, choose_alternative=lambda keys: 4, **options)

    def test_empty_pool_returns_only_winners(self):
        def unexpected(keys):
            self.fail("cannot choose from an empty pool")

        for selected in (
            select_shift(self.order, pairs=self.pairs, feasible=lambda m: False),
            select_shift(
                self.order,
                pairs=self.pairs,
                feasible=lambda m: True,
                exclude={3},
                choose_alternative=unexpected,
            ),
        ):
            for w, source in selected.items():
                self.assertEqual(list(source.rows), [self.order[w].winner])

    def test_equal_gain_uses_config_id(self):
        tables = {w: table({1: 3, 2: 2, 0: 1}) for w in ("A", "B")}
        selected = select_shift(choose(tables, tables, limit=3), pairs=[("A", "B")], feasible=lambda m: True)
        self.assertEqual(list(selected["A"].rows), [0, 1])
