"""Recheck paired deployments and estimate error reduction over repeated workload switches."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from .deployment import audit
from .online import ARMS, TEST
from .protocol import digest
from .scoring import write_csv
from .services import SERVICES


def interval(groups):
    """Exact percentile bootstrap of paired counts with equal-size clusters per service."""
    distribution = Counter({0: 1})
    for group in groups:
        # A draw selects a whole workload, including both trajectories and all arms.
        for _ in group:
            updated = Counter()
            for value, count in distribution.items():
                for change in group:
                    updated[value + change] += count
            distribution = updated
    total = distribution.total()
    count = 0
    for value in sorted(distribution):
        if 40 * count < total:
            lower = value
        count += distribution[value]
        if 40 * count >= 39 * total:
            upper = value
            break
    return lower, upper


def effect(changes):
    """Resample observed workloads within services, keeping all their blocks together."""
    groups = defaultdict(Counter)
    sizes = Counter()
    for (service, workload, _), change in changes.items():
        groups[service][workload] += change
        sizes[service, workload] += 1
    if len(set(sizes.values())) != 1:
        raise ValueError("expected equal nonzero block counts per workload")
    bounds = interval(g.values() for g in groups.values())
    return [round(n * (100 / len(changes)), 2) for n in (sum(changes.values()), *bounds)]


def summarize(pairs):
    """Only the five eligible settings have a common opportunity for selection error."""
    result = {}
    for arm in (*ARMS, "start", "rule_current", "rule_median", "rule_near"):
        rows = [p[arm] for p in pairs.values()]
        item = result[arm] = {
            "infeasible": sum(not r["feasible"] for r in rows),
            "failed": sum(r["failed_at"] is not None for r in rows),
            "changed_vs_repeat": sum(p[arm]["deploy"] != p["repeat"]["deploy"] for p in pairs.values()),
            "repeat_vs_arm": Counter(p["repeat"]["vs_" + arm] for p in pairs.values()),
        }
        if arm == "rule_near":
            continue
        item["errors"] = sum(r["best_feasible"] and r["vs_best"] == "loss" for r in rows)
        item["by_service"] = {
            service: sum(
                p[arm]["best_feasible"] and p[arm]["vs_best"] == "loss"
                for (s, _, _), p in pairs.items()
                if s == service
            )
            for service in SERVICES
        }
        if arm == "repeat" or not all(r["best_feasible"] for r in rows):
            continue
        delta = {
            key: (p[arm]["vs_best"] == "loss") - (p["repeat"]["vs_best"] == "loss")
            for key, p in pairs.items()
        }
        groups = [
            [sum(v for (s, t, _), v in delta.items() if (s, t) == (service, task)) for task in TEST]
            for service in SERVICES
        ]
        item["corrected"] = sum(x > 0 for x in delta.values())
        item["introduced"] = sum(x < 0 for x in delta.values())
        item["reduction_pp"] = 100 * sum(delta.values()) / len(rows)
        item["interval_pp"] = [100 * x / len(rows) for x in interval(groups)]
    return result


def paired(folders, sources):
    pairs, seeds, requests, source_ids = {}, set(), set(), {}
    for folder in folders:
        plan = json.loads((folder / "plan.json").read_text())
        env = json.loads((folder / "environment.json").read_text())
        service, seed = plan["service"], plan["seed"]
        shared = tuple(env[k] for k in ("git", "kernel", "python", "boot", "seconds", "warm"))
        requests.add((shared, digest(plan["request"])))
        if source_ids.setdefault(service, plan["source_digest"]) != plan["source_digest"]:
            raise ValueError("mixed source histories")
        if service not in SERVICES or seed in seeds or len(requests) != 1:
            raise ValueError("inconsistent study or repeated seed")
        seeds.add(seed)
        _, rows = audit(folder, sources / service / "sources")
        for row in rows:
            key = (service, row["task"], seed)
            pairs.setdefault(key, {})[row["arm"]] = row
    counts = Counter((s, t) for s, t, _ in pairs)
    if counts != {(s, t): 2 for s in SERVICES for t in TEST}:
        raise ValueError("expected two complete trajectories per service and task")
    return pairs


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", nargs="+", type=Path)
    parser.add_argument("--sources", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    pairs = paired(args.folders, args.sources)
    args.output.mkdir()
    for service in SERVICES:
        rows = [
            {"seed": seed, **r} for (s, _, seed), p in pairs.items() if s == service for r in p.values()
        ]
        write_csv(service, args.output / f"{service}.csv", rows)
    report = {
        "trajectories": len(pairs),
        "no_feasible_candidate": sum(not p["current"]["best_feasible"] for p in pairs.values()),
        "exploration_violations": sum(p["current"]["violations"] for p in pairs.values()),
        "methods": summarize(pairs),
    }
    print(json.dumps(report, indent=2))
