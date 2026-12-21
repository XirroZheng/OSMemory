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
    selected = {}
    for w in sources:
        table = tables[w]
        if not table:
            raise ValueError("empty source")
        order = sorted(table, key=lambda k: (rank(table[k].metrics), k))
        selected[w] = SourceSelection(order[0], {k: table[k] for k in order[:limit]})
    return selected


def select_shift(ranked, *, pairs, feasible, exclude=()) -> dict[str, SourceSelection]:
    """Keep local winners plus one never-winner whose rank improves across paired sources.

    Each pair is (other condition, target-like condition). Supply the complete
    per-source rankings from select. The caller defines pairing and feasibility.
    """
    pairs = tuple(pairs)
    members = [w for other, similar in pairs for w in (other, similar)]
    if not pairs or len(members) != len(ranked) or set(members) != set(ranked):
        raise ValueError("pair every source exactly once")
    positions = {w: {k: i for i, k in enumerate(s.rows)} for w, s in ranked.items()}
    candidates = set.intersection(*(set(s.rows) for s in ranked.values()))
    candidates.difference_update(exclude)
    candidates.difference_update(s.winner for s in ranked.values())
    eligible = [k for k in candidates if all(feasible(s.rows[k].metrics) for s in ranked.values())]
    if not eligible:
        raise ValueError("no feasible shared nonwinner")

    def priority(key):
        gain = sum(positions[a][key] - positions[b][key] for a, b in pairs)
        return -gain, key

    extra = min(eligible, key=priority)
    return {
        w: SourceSelection(s.winner, {s.winner: s.rows[s.winner], extra: s.rows[extra]})
        for w, s in ranked.items()
    }
