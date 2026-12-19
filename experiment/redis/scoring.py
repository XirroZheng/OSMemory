"""Offline evaluation of budgeted search. No oracle value belongs in the prompt."""

import csv
from math import comb
from statistics import mean

from .dataset import features
from .measure import GRID, METRICS, REF


def rank(metrics):
    ok, bg = metrics["ontime_pct"], metrics["batch_p05"]
    deficit = max(99 - ok, 0) / 99 + max(3500 - bg, 0) / 3500
    return deficit, metrics["p99_ms"]


def baselines(sources, profile):
    """Two deterministic orders, using only the four source grids and target features."""
    def distance(w):
        f = features(sources[w])
        return f["burst"] != profile["burst"], abs(f["rate"] - profile["rate"]), f["rate"]

    orders = {
        w: sorted(table, key=lambda i: (rank(table[i].metrics), i)) for w, table in sources.items()
    }
    nearest = orders[min(sources, key=distance)]
    consensus = sorted(nearest, key=lambda i: (sum(order.index(i) for order in orders.values()), i))
    return {
        "nearest": [i for i in nearest if i != REF],
        "mean_rank": [i for i in consensus if i != REF],
    }


def threshold(table, tolerance):
    feasible = {i: x.metrics["p99_ms"] for i, x in table.items() if not rank(x.metrics)[0]}
    if not feasible:
        raise ValueError("target has no feasible configuration")
    return min(feasible.values()) * (1 + tolerance)


def evaluate(table, choices, budget, tolerance):
    """T=0 for an adequate starting point, B+1 for a complete miss, None if unknown."""
    if len(set([REF, *choices])) != len(choices) + 1 or len(choices) > budget:
        raise ValueError("expected distinct new choices within budget")
    limit = threshold(table, tolerance)
    first, best_ms, violations = None, None, 0
    for step, i in enumerate([REF, *choices]):
        deficit, ms = rank(table[i].metrics)
        if deficit:
            violations += int(step > 0)
        else:
            best_ms = ms if best_ms is None else min(ms, best_ms)
            if ms <= limit and first is None:
                first = step
    complete = len(choices) == budget
    return dict(
        tested=len(choices),
        violations=violations,
        best_ms=best_ms,
        limit_ms=limit,
        first=first,
        cost=first if first is not None else budget + 1 if complete else None,
        **{
            f"hit{k}": int(first <= k) if first is not None else 0 if k <= len(choices) else None
            for k in range(1, budget + 1)
        },
    )


def random_search(table, budget, tolerance):
    """Exact expectation for sampling without replacement after observing REF."""
    limit = threshold(table, tolerance)
    good = {i for i, x in table.items() if not rank(x.metrics)[0] and x.metrics["p99_ms"] <= limit}
    n = len(table) - 1
    prob = [
        1.0 if REF in good else 1 - comb(n - len(good), k) / comb(n, k)
        for k in range(budget + 1)
    ]
    return {"cost": sum(1 - p for p in prob), **{f"hit{k}": prob[k] for k in range(1, budget + 1)}}


def balanced(pairs):
    """Average seeds inside each task, then weight observed tasks equally."""
    by_task = {}
    for task, value in pairs:
        if value is not None:
            by_task.setdefault(task, []).append(value)
    return mean(mean(values) for values in by_task.values()) if by_task else None


def cost_range(row, budget):
    """On interruption after k misses the earliest possible hit is k+1."""
    if row["cost"] is not None:
        return row["cost"], row["cost"]
    return row["tested"] + 1, budget + 1


def compare(rows, control, budget):
    def index(mode):
        return {(r["task"], r["seed"]): r for r in rows if r["mode"] == mode}

    left, right = index("full"), index(control)
    if left.keys() != right.keys():
        raise ValueError("unmatched experimental plan")
    deltas = [
        (k[0], a["cost"] - right[k]["cost"])
        for k, a in left.items()
        if a["cost"] is not None and right[k]["cost"] is not None
    ]
    hits = [
        (k[0], a[f"hit{budget}"] - right[k][f"hit{budget}"])
        for k, a in left.items()
        if a["cost"] is not None and right[k]["cost"] is not None
    ]
    complete = [
        (k[0], a["cost"] - right[k]["cost"])
        for k, a in left.items()
        if a["tested"] == right[k]["tested"] == budget
    ]
    bounds = []
    for key, row in left.items():
        low, high = cost_range(row, budget)
        other_low, other_high = cost_range(right[key], budget)
        bounds.append((key[0], low - other_high, high - other_low))
    return dict(
        delta_low=balanced((w, lo) for w, lo, _ in bounds),
        delta_high=balanced((w, hi) for w, _, hi in bounds),
        complete_pairs=len(complete), complete_delta=balanced(complete),
        control=control, planned=len(left), paired=len(deltas), tasks=len({w for w, _ in deltas}),
        cost_delta=balanced(deltas), hit_delta=balanced(hits),
        wins=sum(x < 0 for _, x in deltas), ties=sum(x == 0 for _, x in deltas),
        losses=sum(x > 0 for _, x in deltas),
    )


def write_csv(path, rows):
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def export_evidence(folder, sources, profiles, tables, paths):
    """Export the numeric grid and actual trials, without host, snapshot or request metadata."""
    winners = {min(table, key=lambda i: (rank(table[i].metrics), i)) for table in sources.values()}
    grid = []
    for role, group in (("source", sources), ("profile", profiles), ("target", tables)):
        for task, table in group.items():
            if role == "profile" and task not in tables:
                continue
            for i, row in sorted(table.items()):
                grid.append(dict(
                    role=role, task=task, **features(table), config=i,
                    period_ms=GRID[i][0], weight=GRID[i][1], ever_won=int(i in winners),
                    feasible=int(rank(row.metrics)[0] == 0),
                    **{key: row.metrics[key] for key in METRICS},
                    **{f"p99_b{s.trial.block}": s.trial.metrics["p99_ms"]
                       for s in row.samples if s.trial.block},
                ))
    write_csv(folder / "grid.csv", grid)
    steps = []
    for path in paths:
        table = tables[path["task"]]
        best = None
        for k, i in enumerate([REF, *path["choices"]]):
            metrics = table[i].metrics
            deficit, ms = rank(metrics)
            if not deficit:
                best = min(best, ms) if best is not None else ms
            steps.append(dict(
                task=path["task"], seed=path["seed"], mode=path["mode"], step=k,
                config=i, period_ms=GRID[i][0], weight=GRID[i][1], ever_won=int(i in winners),
                p99_ms=ms, ontime_pct=metrics["ontime_pct"], batch_p05=metrics["batch_p05"],
                feasible=int(not deficit), best_feasible_ms=best,
            ))
    write_csv(folder / "steps.csv", steps)


def report(root, tables, paths, budget, tolerance):
    rows = []
    for path in paths:
        table = tables[path["task"]]
        result = evaluate(table, path["choices"], budget, tolerance)
        rows.append({**path, **result})
    # Keep the expectation separate from the outcomes of actual paths.
    for task, table in tables.items():
        rows.append({**dict.fromkeys(rows[0]), "task": task, "mode": "random",
                     **random_search(table, budget, tolerance)})
    write_csv(root / "paths.csv", rows)
    modes = list(dict.fromkeys(r["mode"] for r in rows))
    summary = []
    for mode in modes:
        subset = [r for r in rows if r["mode"] == mode]
        known = [r for r in subset if r["cost"] is not None]
        stats = {
            "mode": mode, "planned": len(subset), "known": len(known),
            "tasks": len({r["task"] for r in known}),
            "complete": sum(r["tested"] == budget for r in subset) if mode != "random" else None,
            "cost": balanced((r["task"], r["cost"]) for r in known),
            "cost_low": balanced((r["task"], cost_range(r, budget)[0]) for r in subset),
            "cost_high": balanced((r["task"], cost_range(r, budget)[1]) for r in subset),
        }
        for k in range(1, budget + 1):
            key = f"hit{k}"
            values = [(r["task"], r[key]) for r in subset]
            stats[key] = balanced(values)
            stats[key + "_n"] = sum(v is not None for _, v in values)
            for bound, fill in (("low", 0), ("high", 1)):
                stats[key + "_" + bound] = balanced(
                    (w, v if v is not None else fill) for w, v in values
                )
        summary.append(stats)
    write_csv(root / "summary.csv", summary)
    if "full" in modes:
        paired = [compare(rows, m, budget) for m in ("masked", "winner", "none") if m in modes]
        if paired:
            write_csv(root / "paired.csv", paired)
    return summary
