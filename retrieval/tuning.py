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


def _common_nonwinners(ranked):
    """Prefer a low worst rank, then a low rank sum, across all sources."""
    ranks = {w: {k: pos for pos, k in enumerate(order, 1)} for w, order in ranked.items()}
    eligible = set.intersection(*(set(order[1:]) for order in ranked.values()))

    def priority(k):
        positions = [source[k] for source in ranks.values()]
        return max(positions), sum(positions), k

    return sorted(eligible, key=priority)


def select(tables, *, target, sources, rank, limit, strategy="local") -> dict[str, SourceSelection]:
    """Keep local winners. The caller orders sources without using target outcomes.

    Local fills slots by rank. Cross prioritizes other sources' winners. Common
    requires a shared set of non-winners, with no substitution of missing rows.
    """
    sources = tuple(sources)
    if target in tables or target in sources:
        raise ValueError("target must be held out")
    if not sources or len(set(sources)) != len(sources) or set(sources) != set(tables):
        raise ValueError("expected each source exactly once")
    if type(limit) is not int or limit < 1:
        raise ValueError("positive row budget required")
    ranked = {}
    for w in sources:
        if not tables[w]:
            raise ValueError(f"no evidence for {w}")
        ranked[w] = sorted(tables[w], key=lambda k: (rank(tables[w][k].metrics), k))
    if strategy == "local":
        priority = []
    elif strategy == "cross":
        priority = [order[0] for order in ranked.values()]
    elif strategy == "common":
        priority = _common_nonwinners(ranked)
        if len(priority) < limit - 1:
            raise ValueError("insufficient shared non-winners for the requested budget")
    else:
        raise ValueError("unknown selection strategy")
    selected = {}
    for w, order in ranked.items():
        winner = order[0]
        rows = {}
        for k in dict.fromkeys([winner, *priority, *order]):
            if k in tables[w]:
                rows[k] = tables[w][k]
                if len(rows) == limit:
                    break
        selected[w] = SourceSelection(winner, rows)
    return selected
