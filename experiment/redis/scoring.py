"""Offline Redis evaluation. A missing answer is never a configuration choice."""

import csv
from collections import defaultdict
from statistics import mean

from .measure import REF


def rank(metrics):
    ok, bg = metrics["ontime_pct"], metrics["batch_p05"]
    deficit = max(99 - ok, 0) / 99 + max(3500 - bg, 0) / 3500
    return deficit, metrics["p99_ms"]


def best(table):
    return min(table, key=lambda i: (rank(table[i].metrics), i))


def baselines(task, sources, nearest):
    orders = [sorted(t, key=lambda i: (rank(t[i].metrics), i)) for t in sources.values()]
    consensus = min(orders[0], key=lambda i: (sum(order.index(i) for order in orders), i))
    for mode, config in (
        ("reference", REF),
        ("nearest", best(sources[nearest])),
        ("mean_rank", consensus),
    ):
        yield {"task": task, "mode": mode, "seed": 0, "config": config}


def answer(reply, mapping, expected_model):
    """Decode the original response, never a cached configuration."""
    if "error" in reply:
        return None, reply["error"]
    if reply["model"] != expected_model:
        return None, "unverified_model"
    letter = reply["raw"].strip()
    if reply["finish"] != "stop" or letter not in mapping:
        return None, "invalid_choice"
    return mapping[letter], None


def evaluate(tables, decisions):
    scores = []
    for d in decisions:
        table = tables[d["task"]]
        oracle = best(table)
        optimum = table[oracle].metrics
        opt_ms = optimum["p99_ms"] if rank(optimum)[0] == 0 else None
        i = d["config"]
        metrics = table[i].metrics if i is not None else None
        feasible = rank(metrics)[0] == 0 if metrics else None
        p99 = metrics["p99_ms"] if metrics else None
        scores.append(
            {
                "task": d["task"],
                "mode": d["mode"],
                "seed": d["seed"],
                "config": i,
                "error": d.get("error"),
                "feasible": feasible,
                "p99": p99,
                "oracle": oracle if opt_ms is not None else None,
                "opt_ms": opt_ms,
                "regret": 100 * (p99 / opt_ms - 1) if feasible else None,
                "tokens": d.get("tokens"),
                "seconds": d.get("seconds"),
            }
        )
    return scores


def task_mean(rows, field):
    groups = defaultdict(list)
    for row in rows:
        if row[field] is not None:
            groups[row["task"]].append(row[field])
    return mean(mean(group) for group in groups.values()) if groups else None


def paired_results(scores):
    by_mode = defaultdict(dict)
    for row in scores:
        by_mode[row["mode"]][row["task"], row["seed"]] = row
    for method, control in (
        ("common", "common_masked"),
        ("common", "top2"),
        ("common", "winner"),
        ("common", "none"),
        ("cross", "top2"),
        ("cross", "cross_masked"),
    ):
        if method not in by_mode or control not in by_mode:
            continue
        left, right = by_mode[method], by_mode[control]
        if left.keys() != right.keys():
            raise ValueError("paired methods require identical tasks and seeds")
        valid = [
            (a, right[k])
            for k, a in left.items()
            if a["config"] is not None and right[k]["config"] is not None
        ]
        paired = [
            {"task": a["task"], "delta": a["regret"] - b["regret"]}
            for a, b in valid
            if a["feasible"] and b["feasible"]
        ]
        yield {
            "method": method,
            "control": control,
            "planned": len(left),
            "answered": len(valid),
            "method_feasible": sum(a["feasible"] for a, _ in valid),
            "control_feasible": sum(b["feasible"] for _, b in valid),
            "both_feasible": len(paired),
            "tasks": len({p["task"] for p in paired}),
            "delta_pp": task_mean(paired, "delta"),
            "wins": sum(p["delta"] < 0 for p in paired),
            "ties": sum(p["delta"] == 0 for p in paired),
            "losses": sum(p["delta"] > 0 for p in paired),
        }


def save_scores(path, scores):
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(scores[0]))
        writer.writeheader()
        writer.writerows(scores)
    for mode in dict.fromkeys(p["mode"] for p in scores):
        rows = [p for p in scores if p["mode"] == mode]
        valid = [p for p in rows if p["config"] is not None]
        feasible = [p for p in valid if p["feasible"]]
        tokens = [p["tokens"] for p in rows if type(p["tokens"]) is int and p["tokens"] > 0]
        print(
            mode,
            "planned",
            len(rows),
            "answered",
            len(valid),
            "feasible",
            len(feasible),
            "tasks",
            len({p["task"] for p in feasible}),
            "regret_pct",
            task_mean(rows, "regret"),
            "input_tokens",
            mean(tokens) if tokens else None,
            "usage_n",
            len(tokens),
        )
    for pair in paired_results(scores):
        print(pair)
