"""Discrete Gaussian-process search over the fixed tuning grid."""

from math import log, sqrt

from .protocol import GRID, rank

# Product kernel on ordered levels. One step on any axis halves correlation.
_LEVELS = [sorted(set(axis)) for axis in zip(*GRID)]
_POINTS = [tuple(axis.index(v) for axis, v in zip(_LEVELS, point)) for point in GRID]
_CORR = [[0.5 ** sum(abs(x - y) for x, y in zip(a, b)) for b in _POINTS] for a in _POINTS]
_LOG_TOLERANCE = log(1.05)


def _loss(metrics):
    deficit, ms = rank(metrics)
    return deficit, log(ms)


def _posterior(observed, prior):
    """Condition two independent GPs with shared correlation on this block's exact readings."""
    first = next(iter(observed.values()))
    means = [_loss(first if prior is None else prior[i]) for i in range(len(GRID))]
    cov = _CORR
    for i, metrics in observed.items():
        deficit, latency = _loss(metrics)
        dd, dt = deficit - means[i][0], latency - means[i][1]
        row = cov[i]
        weights = [v / row[i] for v in row]
        means = [(d + w * dd, t + w * dt) for (d, t), w in zip(means, weights)]
        cov = [[c - w * r for c, r in zip(cs, row)] for cs, w in zip(cov, weights)]
    return [(d, t, sqrt(max(0, cov[i][i]))) for i, (d, t) in enumerate(means)]


def choose(observed, prior=None):
    """Pick one untried ID, or stop. The host supplies the first probe and enforces the budget."""
    if not observed:
        raise ValueError("expected the shared first probe")
    if len(observed) == len(GRID):
        return None

    # Two-sigma lower confidence bounds, with fixed residual standard deviations
    # of 0.01 normalized deficit and log(1.05) log-latency units.
    deficit, latency, candidate = min(
        (max(0, d - 2 * 0.01 * s), t - 2 * _LOG_TOLERANCE * s, i)
        for i, (d, t, s) in enumerate(_posterior(observed, prior)) if i not in observed
    )
    best_d, best_t = min(map(_loss, observed.values()))
    if not best_d and (deficit or best_t <= latency + _LOG_TOLERANCE):
        return None
    return candidate
