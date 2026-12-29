"""Select measured configurations from source workloads under a per-source row budget."""

from collections import defaultdict
from collections.abc import Hashable
from dataclasses import dataclass
from statistics import median

from memory.trials import ArchivedTrial


@dataclass(frozen=True)
class Evidence:
    metrics: dict
    samples: tuple[ArchivedTrial, ...]


@dataclass(frozen=True)
class SourceSelection:
    winner: Hashable
    rows: dict[Hashable, Evidence]


def aggregate(trials, *, config_key, blocks):
    """Group repeats before ranking. Reject collisions, missing repeats and mixed objectives."""
    expected = list(blocks)
    if (
        not expected
        or any(type(b) is not int or b < 0 for b in expected)
        or len(set(expected)) != len(expected)
    ):
        raise ValueError("expected distinct nonnegative trial blocks")
    expected.sort()
    groups = defaultdict(list)
    features, settings = {}, {}
    schema = None
    for sample in trials:
        t = sample.trial
        if schema is None:
            schema = t.objective, t.metrics.keys()
        if schema != (t.objective, t.metrics.keys()):
            raise ValueError("inconsistent objective or metrics")
        if features.setdefault(t.workload, t.features) != t.features:
            raise ValueError("inconsistent workload features")
        key = config_key(t.settings)
        if settings.setdefault(key, t.settings) != t.settings:
            raise ValueError("inconsistent settings for configuration")
        groups[t.workload, key].append(sample)
    tables = {}
    for (workload, config), group in groups.items():
        group.sort(key=lambda s: s.trial.block)
        if [s.trial.block for s in group] != expected:
            raise ValueError(f"missing or duplicate blocks for {workload} / {config}")
        first = group[0].trial
        metrics = {k: median(s.trial.metrics[k] for s in group) for k in first.metrics}
        tables.setdefault(workload, {})[config] = Evidence(metrics, tuple(group))
    return tables


def select(tables, *, target, sources, rank, limit) -> dict[str, SourceSelection]:
    """Take each source's best rows in the source order supplied by the caller."""
    sources = tuple(sources)
    if target in tables or target in sources:
        raise ValueError("target must be held out")
    if not sources or len(set(sources)) != len(sources) or set(sources) != set(tables):
        raise ValueError("expected each source exactly once")
    if type(limit) is not int or limit < 1:
        raise ValueError("positive row budget required")
    return {w: _top(tables[w], rank, limit) for w in sources}


def _top(table, rank, limit):
    if not table:
        raise ValueError("empty source")
    order = sorted(table, key=lambda k: (rank(table[k].metrics), k))
    return SourceSelection(order[0], {k: table[k] for k in order[:limit]})


def restrict_candidates(table, candidates, *, rank, limit=None) -> SourceSelection:
    """Rank only eligible configurations before spending the history row budget."""
    keys = tuple(candidates)
    if not keys or len(set(keys)) != len(keys) or any(k not in table for k in keys):
        raise ValueError("expected distinct candidates present in the source")
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("positive row budget required")
    return _top({k: table[k] for k in keys}, rank, limit)


def matched_sources(sources, *, service, rate, burst, rank):
    """Match service and arrival pattern before ranking any configuration."""
    distances = {}
    for workload, table in sources.items():
        first = next(iter(table.values()), None)
        if not first or not first.samples:
            raise ValueError("missing source evidence")
        features = first.samples[0].trial.features
        if not {"service", "burst", "rate"} <= features.keys():
            raise ValueError("missing source features")
        if features["service"] == service and features["burst"] == burst:
            distances[workload] = abs(features["rate"] - rate)
    if len(distances) < 2 or len(set(distances.values())) != len(distances):
        raise ValueError("need distinct near and far sources with unambiguous distances")
    ordered = sorted(distances, key=distances.get)
    return {
        mode: {w: _top(sources[w], rank, 1)}
        for mode, w in (("near", ordered[0]), ("far", ordered[-1]))
    }


def probe_distances(sources, probe, *, config_key, groups):
    """Compare one observation to source medians at the same setting. Scale on sources only."""
    if not sources or not groups or any(not keys for keys in groups.values()):
        raise ValueError("expected sources and nonempty metric groups")
    rows = {}
    for name, table in sources.items():
        row = table[config_key(probe.settings)]
        old = row.samples[0].trial
        if (old.settings != probe.settings or old.objective != probe.objective
                or old.features["service"] != probe.features["service"]):
            raise ValueError("incomparable probe")
        rows[name] = row.metrics

    def span(key):
        values = [r[key] for r in rows.values()]
        return max(values) - min(values)

    scales = {k: span(k) for keys in groups.values() for k in keys}
    result = {}
    for name, row in rows.items():
        gaps = {k: min(1, abs(probe.metrics[k] - row[k]) / s) if s else 0
                for k, s in scales.items()}
        result[name] = {g: sum(gaps[k] for k in keys) / len(keys) for g, keys in groups.items()}
    return result
