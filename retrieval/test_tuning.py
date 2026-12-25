"""L4 groups repeated windows and spends a separate row budget for each source."""

from dataclasses import replace
from operator import itemgetter
from unittest import TestCase

from memory.trials import ArchivedTrial, Trial

from .tuning import Evidence, aggregate, matched_sources, restrict_candidates, select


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

    def test_candidate_ranking_excludes_the_global_winner(self):
        source = table({1: 1, 2: 9, 3: 9})
        selected = restrict_candidates(source, iter([3, 2]), rank=itemgetter("loss"))
        self.assertEqual(selected.winner, 2)
        self.assertEqual(set(selected.rows), {2, 3})
        self.assertIs(selected.rows[3], source[3])
        for invalid in ([], [2, 2], [2, 4]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                restrict_candidates(source, invalid, rank=itemgetter("loss"))

    def test_one_row_after_filtering_already_observed_configurations(self):
        source = table({1: 1, 2: 9, 3: 4, 4: 2})

        def select_row(keys):
            return restrict_candidates(source, keys, rank=itemgetter("loss"), limit=1)

        self.assertEqual(select_row(source.keys() - {1}).rows, {4: source[4]})
        self.assertEqual(select_row(source.keys() - {1, 4}).rows, {3: source[3]})
        self.assertEqual(list(source), [1, 2, 3, 4])
        with self.assertRaises(ValueError):
            restrict_candidates(source, source, rank=itemgetter("loss"), limit=0)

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


class MatchTests(TestCase):
    def setUp(self):
        rows = []
        for name, service, rate, burst in (
            ("low", "db", 50, 1), ("high", "db", 80, 1),
            ("other", "app", 60, 1), ("steady", "db", 180, 0),
        ):
            for period, latency in ((10, 5), (50, 1)):
                features = {"rate": rate, "service": service, "burst": burst}
                row = sample(1, latency, 4000)
                trial = replace(row.trial, workload=name, features=features, settings={"period": period})
                rows.append(replace(row, trial=trial))
        self.sources = grouped(rows, [1])

    def match(self, rate):
        return matched_sources(
            self.sources, service="db", rate=rate, burst=1, rank=itemgetter("latency")
        )

    def test_equal_row_budget_and_distance_order(self):
        for rate, near, far in [(60, "low", "high"), (82, "high", "low")]:
            result = self.match(rate)
            for arm, name in (("near", near), ("far", far)):
                self.assertEqual(list(result[arm]), [name])
                self.assertEqual(result[arm][name].winner, 50)
                self.assertEqual(result[arm][name].rows, {50: self.sources[name][50]})

    def test_ambiguous_and_missing_matches(self):
        with self.assertRaises(ValueError):
            self.match(65)
        del self.sources["low"]
        with self.assertRaises(ValueError):
            self.match(55)
