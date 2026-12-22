"""Offline evaluation of budgeted search. No oracle value belongs in the prompt."""

import csv
from itertools import combinations
from math import comb
from statistics import mean

from .dataset import features
from .protocol import CANDIDATE_MODES, GRID, METRICS, rank


def baselines(sources, profile, *, start, candidate=None):
    """Rank untried settings using only source evidence and the known target load."""

    def distance(w):
        f = features(sources[w])
        return f["burst"] != profile["burst"], abs(f["rate"] - profile["rate"]), f["rate"]

    orders = {w: sorted(table, key=lambda i: (rank(table[i].metrics), i)) for w, table in sources.items()}
    nearest = orders[min(sources, key=distance)]
    consensus = sorted(nearest, key=lambda i: (sum(order.index(i) for order in orders.values()), i))
    result = {
        "nearest": [i for i in nearest if i != start],
        "mean_rank": [i for i in consensus if i != start],
    }
    if candidate is not None:
        if candidate not in result["nearest"]:
            raise ValueError("expected an untried candidate")
        result["candidate_first"] = [candidate, *(i for i in result["nearest"] if i != candidate)]
    return result


def threshold(table, tolerance):
    feasible = {i: x.metrics["p99_ms"] for i, x in table.items() if not rank(x.metrics)[0]}
    if not feasible:
        raise ValueError("target has no feasible configuration")
    return min(feasible.values()) * (1 + tolerance)


def evaluate(table, choices, budget, tolerance, *, start):
    """T=0 for an adequate starting point, B+1 for a complete miss, None if unknown."""
    if len({start, *choices}) != len(choices) + 1 or len(choices) > budget:
        raise ValueError("expected distinct new choices within budget")
    limit = threshold(table, tolerance)
    first, best_ms, violations = None, None, 0
    for step, i in enumerate([start, *choices]):
        deficit, ms = rank(table[i].metrics)
        if deficit:
            violations += int(step > 0)
        else:
            best_ms = ms if best_ms is None else min(ms, best_ms)
            if ms <= limit and first is None:
                first = step
    cost = first
    if first is None and len(choices) == budget:
        cost = budget + 1
    return dict(
        tested=len(choices),
        violations=violations,
        best_ms=best_ms,
        limit_ms=limit,
        first=first,
        cost=cost,
        stop_trials=min(cost, budget) if cost is not None else None,
        **{
            f"hit{k}": int(first <= k) if first is not None else 0 if k <= len(choices) else None
            for k in range(1, budget + 1)
        },
    )


def random_search(table, budget, tolerance, *, start):
    """Exact expectation for sampling without replacement after the initial observation."""
    limit = threshold(table, tolerance)
    good = {i for i, x in table.items() if not rank(x.metrics)[0] and x.metrics["p99_ms"] <= limit}
    n = len(table) - 1
    prob = [1.0 if start in good else 1 - comb(n - len(good), k) / comb(n, k) for k in range(budget + 1)]
    return {
        "cost": sum(1 - p for p in prob),
        "stop_trials": sum(1 - p for p in prob[:-1]),
        **{f"hit{k}": prob[k] for k in range(1, budget + 1)},
    }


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


def compare(rows, method, control, budget):
    def index(mode):
        subset = [r for r in rows if r["mode"] == mode]
        lookup = {(r["task"], r["seed"]): r for r in subset}
        if len(lookup) != len(subset):
            raise ValueError("duplicate trajectory within an experimental arm")
        return lookup

    left, right = index(method), index(control)
    if left.keys() != right.keys():
        raise ValueError("unmatched experimental plan")

    def differences(field):
        return [
            (k[0], a[field] - right[k][field])
            for k, a in left.items()
            if a.get(field) is not None and right[k].get(field) is not None
        ]

    deltas = differences("cost")
    hits = differences(f"hit{budget}")
    first_try = differences("first_try_cost")
    tokens = differences("stop_tokens")
    complete = [
        (k[0], a["cost"] - right[k]["cost"])
        for k, a in left.items()
        if a["tested"] == right[k]["tested"] == budget
    ]
    bounds, early = [], []
    for key, row in left.items():
        low, high = cost_range(row, budget)
        other_low, other_high = cost_range(right[key], budget)
        bounds.append((key[0], low - other_high, high - other_low))
        if budget >= 2:
            # After two observed misses, Hit@2 is known even if the final cost is missing.
            worst = int(high <= 2) - int(other_low <= 2)
            best = int(low <= 2) - int(other_high <= 2)
            early.append((key[0], worst, best))
    known_early = [(w, lo) for w, lo, hi in early if lo == hi]
    return {
        "delta_low": balanced((w, lo) for w, lo, _ in bounds),
        "delta_high": balanced((w, hi) for w, _, hi in bounds),
        "complete_pairs": len(complete),
        "complete_delta": balanced(complete),
        "method": method,
        "control": control,
        "planned": len(left),
        "paired": len(deltas),
        "tasks": len({w for w, _ in deltas}),
        "first_try_pairs": len(first_try),
        "first_try_delta": balanced(first_try),
        "token_pairs": len(tokens),
        "stop_token_delta": balanced(tokens),
        "cost_delta": balanced(deltas),
        "stop_trials_delta": balanced(differences("stop_trials")),
        "hit2_delta": balanced(known_early),
        "hit2_pairs": len(known_early),
        "hit2_low": balanced((w, lo) for w, lo, _ in early),
        "hit2_high": balanced((w, hi) for w, _, hi in early),
        "hit_delta": balanced(hits),
        "wins": sum(x < 0 for _, x in deltas),
        "ties": sum(x == 0 for _, x in deltas),
        "losses": sum(x > 0 for _, x in deltas),
    }


def write_csv(service, path, rows):
    rows = [{"service": service} | row for row in rows]
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def export_evidence(service, folder, sources, profiles, tables, heldout, items, paths):
    """Export the numeric grid and actual trials, without host, snapshot or request metadata."""
    winners = {min(table, key=lambda i: (rank(table[i].metrics), i)) for table in sources.values()}
    grid, windows = [], []
    for role, group in (
        ("source", sources),
        ("profile", profiles),
        ("target", tables),
        ("validation", heldout),
    ):
        for task, table in group.items():
            if role == "profile" and task not in tables:
                continue
            traffic = features(table)
            for i, row in sorted(table.items()):
                windows.extend(
                    dict(role=role, task=task, config=i, block=s.trial.block, **s.trial.metrics)
                    for s in row.samples
                )
                grid.append(
                    dict(
                        role=role,
                        task=task,
                        burst=traffic["burst"],
                        rate=traffic["rate"],
                        config=i,
                        period_ms=GRID[i][0],
                        weight=GRID[i][1],
                        ever_won=int(i in winners),
                        feasible=int(rank(row.metrics)[0] == 0),
                        **{key: row.metrics[key] for key in METRICS},
                    )
                )
    write_csv(service, folder / "grid.csv", grid)
    write_csv(service, folder / "windows.csv", windows)
    history = [
        {
            "task": item["task"],
            "seed": item["seed"],
            "mode": item["mode"],
            "source": row["source"],
            "config": row["config"],
            "winner": int(row["winner"]),
            "hidden": int(row["hidden"]),
        }
        for item in items
        for row in item["evidence"]
    ]
    write_csv(service, folder / "history.csv", history)
    menus = {}
    for item in items:
        key = item["task"], item["seed"]
        if menus.setdefault(key, item["menu"]) != item["menu"]:
            raise ValueError("unmatched menu within a comparison")
    write_csv(
        service,
        folder / "menus.csv",
        [
            {"task": w, "seed": seed, "letter": label, "config": i}
            for (w, seed), menu in menus.items()
            for label, i in menu.items()
        ],
    )
    steps = []
    for path in paths:
        table = tables[path["task"]]
        best = None
        if path["start"] not in profiles[path["task"]]:
            raise ValueError("starting configuration does not match the profile")
        for k, i in enumerate([path["start"], *path["choices"]]):
            metrics = table[i].metrics
            deficit, ms = rank(metrics)
            if not deficit:
                best = min(best, ms) if best is not None else ms
            steps.append(
                {
                    "task": path["task"],
                    "seed": path["seed"],
                    "mode": path["mode"],
                    "step": k,
                    "config": i,
                    "period_ms": GRID[i][0],
                    "weight": GRID[i][1],
                    "ever_won": int(i in winners),
                    "p99_ms": ms,
                    "ontime_pct": metrics["ontime_pct"],
                    "batch_p05": metrics["batch_p05"],
                    "feasible": int(not deficit),
                    "best_feasible_ms": best,
                }
            )
    write_csv(service, folder / "steps.csv", steps)


def search_usage(path, result, budget):
    """Stop counting at first success or exhaustion. Incomplete usage stays missing."""
    first_try = path.get("first_try_steps")
    if first_try is None:
        return {"first_try_cost": None, "stop_tokens": None}
    cost, hit = result["cost"], result["first"]
    first_cost = cost if first_try == budget or (hit is not None and hit <= first_try) else None
    end = result["stop_trials"]
    # Zero trials cost no input tokens, an unknown stopping point stays unknown.
    stop = path["through_step"][end - 1] if end else end
    return {"first_try_cost": first_cost, "stop_tokens": stop}


def shared_candidates(items):
    """Identify the nonwinner from displayed evidence alone, including for Winner comparisons."""
    candidates = {}
    for arm in items:
        if arm["mode"] not in CANDIDATE_MODES:
            continue
        task = arm["task"]
        extra = {r["config"] for r in arm["evidence"] if not r["winner"]}
        candidate = next(iter(extra), None)
        if len(extra) > 1 or candidates.setdefault(task, candidate) != candidate:
            raise ValueError("expected the same candidate or no candidate for each target")
    return candidates


def candidate_stats(candidate, table, choices, result):
    """Separate exposure at any step from exposure before the offline stop."""
    step = good = tried = None
    if candidate is not None:
        deficit, latency = rank(table[candidate].metrics)
        good = int(not deficit and latency <= result["limit_ms"])
        if candidate in choices:
            step = choices.index(candidate) + 1
        if step is not None or result["cost"] is not None:
            tried = int(step is not None and (result["first"] is None or step <= result["first"]))
    return {
        "candidate": candidate,
        "candidate_good": good,
        "candidate_first": step,
        "candidate_by_stop": tried,
    }


def report(service, root, tables, paths, budget, tolerance, candidates, arms):
    rows, starts = [], {}
    for path in paths:
        task, start = path["task"], path["start"]
        if starts.setdefault(task, start) != start:
            raise ValueError("different starting configurations within a target")
        table = tables[task]
        result = evaluate(table, path["choices"], budget, tolerance, start=start)
        extra = candidate_stats(candidates.get(task), table, path["choices"], result)
        rows.append({**path, **result, **search_usage(path, result, budget), **extra})
    # Keep the expectation separate from the outcomes of actual paths.
    for task, table in tables.items():
        rows.append(
            {
                **dict.fromkeys(rows[0]),
                "task": task,
                "mode": "random",
                "start": starts[task],
                **random_search(table, budget, tolerance, start=starts[task]),
            }
        )
    write_csv(service, root / "paths.csv", rows)
    modes = list(dict.fromkeys(r["mode"] for r in rows))
    summary = []
    for mode in modes:
        subset = [r for r in rows if r["mode"] == mode]
        known = [r for r in subset if r["cost"] is not None]
        stats = {
            "mode": mode,
            "planned": len(subset),
            "known": len(known),
            "tasks": len({r["task"] for r in known}),
            "complete": sum(r["tested"] == budget for r in subset) if mode != "random" else None,
            "cost": balanced((r["task"], r["cost"]) for r in known),
            "stop_trials": balanced((r["task"], r["stop_trials"]) for r in known),
            "cost_low": balanced((r["task"], cost_range(r, budget)[0]) for r in subset),
            "cost_high": balanced((r["task"], cost_range(r, budget)[1]) for r in subset),
        }
        for field in ("initial_tokens", "stop_tokens", "first_try_cost"):
            stats[field] = balanced((r["task"], r.get(field)) for r in subset)
            stats[field + "_n"] = sum(r.get(field) is not None for r in subset)
        for k in range(1, budget + 1):
            key = f"hit{k}"
            values = [(r["task"], r[key]) for r in subset]
            stats[key] = balanced(values)
            stats[key + "_n"] = sum(v is not None for _, v in values)
            for bound, fill in (("low", 0), ("high", 1)):
                stats[key + "_" + bound] = balanced((w, v if v is not None else fill) for w, v in values)
        summary.append(stats)
    write_csv(service, root / "summary.csv", summary)
    # Follow the protocol order even if the validation subset starts with rotated arms.
    paired = [compare(rows, a, b, budget) for a, b in combinations(arms, 2)]
    if paired:
        write_csv(service, root / "paired.csv", paired)
    return summary
