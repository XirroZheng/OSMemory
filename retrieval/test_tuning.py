"""L4 groups repeated windows and spends a separate row budget for each source."""

from dataclasses import replace
from operator import itemgetter
from unittest import TestCase

from memory.trials import ArchivedTrial, Trial

from .tuning import Evidence, aggregate, select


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


def choose(tables, sources, *, limit=2, strategy="cross"):
    return select(
        tables,
        target="T",
        sources=sources,
        rank=itemgetter("loss"),
        limit=limit,
        strategy=strategy,
    )


class SelectionTests(TestCase):
    def test_other_winners_follow_relevance_but_scores_are_local(self):
        tables = {
            "A": table({1: 1, 2: 2, 3: 30, 4: 40}),
            "B": table({1: 9, 3: 2}),
            "C": table({1: 8, 4: 3}),
        }
        selected = choose(tables, ["C", "B", "A"])
        self.assertEqual(list(selected), ["C", "B", "A"])
        self.assertEqual({w: s.winner for w, s in selected.items()}, {"A": 1, "B": 3, "C": 4})
        self.assertEqual(list(selected["A"].rows), [1, 4])
        self.assertIs(selected["A"].rows[4], tables["A"][4])
        self.assertEqual(list(choose(tables, ["B", "C", "A"])["A"].rows), [1, 3])
        top2 = choose(tables, ["C", "B", "A"], strategy="local")
        self.assertEqual(list(top2["A"].rows), [1, 2])
        for workload in tables:
            self.assertEqual(len(selected[workload].rows), len(top2[workload].rows))

    def test_duplicate_or_unmeasured_winner_falls_back_to_local_rank(self):
        tables = {
            "A": table({3: 9, 2: 9, 1: 1}),
            "B": table({1: 2}),
            "C": table({4: 3}),
        }
        selected = choose(tables, ["B", "C", "A"])
        self.assertEqual(list(selected["A"].rows), [1, 2])
        self.assertEqual(list(selected["B"].rows), [1])
        self.assertEqual(list(selected["C"].rows), [4])
        for limit in (1, 2, 4):
            single = choose({"A": tables["A"]}, ["A"], limit=limit)
            self.assertEqual(list(single["A"].rows), [1, 2, 3][:limit])

    def test_common_nonwinner_uses_worst_rank_then_sum_and_id(self):
        tables = {
            "A": table({0: 1, 1: 2, 2: 3, 3: 4, 4: 5}),
            "B": table({4: 1, 2: 2, 3: 3, 0: 4, 1: 5}),
            "C": table({4: 1, 1: 2, 3: 3, 2: 4, 0: 5}),
        }
        for order in (["A", "B", "C"], ["C", "A", "B"]):
            selected = choose(tables, order, strategy="common", limit=4)
            for w in order:
                self.assertEqual(selected[w].winner, 0 if w == "A" else 4)
                self.assertEqual(list(selected[w].rows), [selected[w].winner, 2, 3, 1])
                self.assertIs(selected[w].rows[2], tables[w][2])
        # Tied worst ranks and sums are resolved by configuration ID.
        x = {"A": table({0: 1, 1: 2, 2: 3}), "B": table({0: 1, 2: 2, 1: 3})}
        self.assertEqual(list(choose(x, x, strategy="common")["A"].rows), [0, 1])

    def test_common_rejects_missing_or_winning_candidates(self):
        tables = {"A": table({1: 1, 2: 2, 3: 3}), "B": table({2: 1, 1: 2, 4: 3})}
        with self.assertRaisesRegex(ValueError, "insufficient shared"):
            choose(tables, tables, strategy="common")
        with self.assertRaisesRegex(ValueError, "unknown selection"):
            choose(tables, tables, strategy="other")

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
