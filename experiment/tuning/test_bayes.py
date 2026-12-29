from math import log, sqrt
from unittest import TestCase

from .bayes import _posterior, choose
from .protocol import GRID


def metrics(ms, ontime=100, batch=4000):
    return dict(p99_ms=ms, ontime_pct=ontime, batch_p05=batch)


class BayesTest(TestCase):
    def test_cold_uses_farthest_levels_and_breaks_ties_by_id(self):
        start = GRID.index((50, 100, 60))
        observed = {start: metrics(8)}
        self.assertEqual(choose(observed), GRID.index((10, 400, 50)))
        self.assertEqual(choose({0: metrics(8)}), len(GRID) - 1)
        self.assertEqual(observed, {start: metrics(8)})

    def test_conditional_moments_on_three_adjacent_quota_levels(self):
        # Adjacent correlation 1/2, endpoint correlation 1/4. The middle gets
        # weight (1/2)/(1+1/4) = 0.4 on each endpoint, variance 1 - 2*0.4/2.
        observed = {0: metrics(4), 2: metrics(1, batch=3150)}
        moments = _posterior(observed, None)
        d, t, s = moments[1]
        self.assertAlmostEqual(d, 0.04)
        self.assertAlmostEqual(t, 0.6 * log(4))
        self.assertAlmostEqual(s, sqrt(0.6))
        self.assertEqual(moments[0][2], 0)
        self.assertEqual(moments[2][2], 0)

    def test_history_residual_changes_next_probe(self):
        prior = dict.fromkeys(range(len(GRID)), metrics(10))
        prior[1], prior[2], prior[3] = metrics(1), metrics(2), metrics(3)
        observed = {0: metrics(10)}
        self.assertEqual(choose(observed, prior), 1)
        observed[1] = metrics(8)
        # A poor reading at 1 raises adjacent 2 more than it raises 3.
        self.assertEqual(choose(observed, prior), 3)
        self.assertEqual(prior[1], metrics(1))
        self.assertEqual(choose({0: metrics(10)}, prior), 1)

    def test_feasibility_takes_priority_and_stop_requires_a_feasible_incumbent(self):
        prior = dict.fromkeys(range(len(GRID)), metrics(1, ontime=80))
        observed = {0: prior[0]}
        self.assertIsNotNone(choose(observed, prior))
        prior[2] = metrics(20, batch=3000)
        prior[3] = metrics(30)
        self.assertEqual(choose(observed, prior), 3)
        observed[3] = prior[3]
        self.assertIsNone(choose(observed, prior))

    def test_stop_when_optimistic_improvement_is_inside_tolerance(self):
        prior = dict.fromkeys(range(len(GRID)), metrics(11))
        prior[0] = metrics(10)
        observed = {0: prior[0]}
        self.assertIsNone(choose(observed, prior))
        prior[1] = metrics(9)
        self.assertEqual(choose(observed, prior), 1)
        self.assertIsNone(choose(prior, prior))
        with self.assertRaises(ValueError):
            choose({})
