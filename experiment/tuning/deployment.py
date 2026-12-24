"""Verify the event order and archived observations before comparing actual deployments."""

import argparse
import json
import random
from pathlib import Path

from memory.trials import ArchivedTrial
from retrieval.tuning import aggregate

from .measure import trial_result
from .online import (
    ARMS,
    BLOCK_IDS,
    INSTRUCTIONS,
    STEPS,
    SWITCHES,
    TEST,
    episode,
    read,
    source_bank,
)
from .protocol import config_id, digest, rank, trial_digest
from .scoring import write_csv


def compare(left, right):
    """Feasibility first. Ties include two failures or feasible p99 within a factor of 1.05."""
    a, x = rank(left)
    b, y = rank(right)
    if a or b:
        return "tie" if a and b else "loss" if a else "win"
    return "win" if x * 1.05 < y else "loss" if y * 1.05 < x else "tie"


def outcomes(task, lock, samples):
    grid = aggregate(samples, config_key=config_id, blocks=BLOCK_IDS)[task]
    scores = {i: e.metrics for i, e in grid.items()}
    deploy = lock["deploy"]
    route = lock["tried"]
    candidates = [deploy["start"], *route]
    best = min(candidates, key=lambda i: rank(scores[i]))
    for arm, choice in deploy.items():
        m = scores[choice]
        yield {
            "task": task,
            "arm": arm,
            "start": deploy["start"],
            **{f"step{k + 1}": route[k] if k < len(route) else None for k in range(STEPS)},
            "failed_at": lock["failures"].get(arm),
            "deploy": choice,
            "feasible": int(not rank(m)[0]),
            "passing_windows": sum(not rank(s.trial.metrics)[0] for s in grid[choice].samples),
            **m,
            "best_seen": best,
            "best_p99_ms": scores[best]["p99_ms"],
            "best_feasible": int(not rank(scores[best])[0]),
            "vs_best": compare(m, scores[best]),
            **{f"vs_{a}": compare(m, scores[i]) for a, i in deploy.items()},
        }


def audit(folder, source_dir):
    plan = json.loads((folder / "plan.json").read_text())
    env = json.loads((folder / "environment.json").read_text())
    if "trials" not in env:
        raise ValueError("incomplete measurement archive")
    service = env["service"]
    sources, source_env = source_bank(source_dir, service)
    tasks = list(TEST)
    random.Random(env["seed"]).shuffle(tasks)
    if (
        env["stage"] != "online"
        or env["status"]
        or plan["seed"] != env["seed"]
        or plan["tasks"] != tasks
        or digest(plan["switches"]) != digest(SWITCHES)
        or set(env["trials"]) != set(tasks)
        or plan["service"] != service
        or plan["steps"] != STEPS
        or plan["cap"] != source_env["cap"]
        or plan["cap"] != env["cap"]
        or plan["source_digest"] != digest(source_env)
        or tuple(plan["arms"]) != ARMS
        or tuple(plan["blocks"]) != BLOCK_IDS
        or plan["request"]["instructions"] != INSTRUCTIONS
    ):
        raise ValueError("unexpected study plan")
    rows = iter((folder / "rows.jsonl").read_text().splitlines())
    seen, results = set(), []
    for task in tasks:
        groups = {}

        def check(block, name, rate, burst, i, seed, *, prior=None, root, groups=groups):
            row = json.loads(next(rows))
            expected = {
                "service": service,
                "block": block,
                "workload": name,
                "rate": rate,
                "burst": burst,
                "config": i,
                "seed": seed,
                "store": str(root.relative_to(folder)),
                "prior": list(prior) if prior else None,
                "n": rate * env["seconds"],
            }
            if any(row[k] != v for k, v in expected.items()):
                raise ValueError("window does not match the schedule")
            sample = ArchivedTrial(trial_result(row), *row["snapshots"])
            ids = {sample.trial.trial_id, sample.before, sample.after}
            if len(ids) != 3 or not seen.isdisjoint(ids):
                raise ValueError("reused trial or snapshot")
            seen.update(ids)
            groups.setdefault(root, []).append(sample)

        lock = episode(folder, task, plan, sources, check, None)
        for root, group in groups.items():
            if trial_digest(group) != trial_digest(read(root, service, task)):
                raise ValueError("window and L3 disagree")
        if trial_digest(s for group in groups.values() for s in group) != env["trials"][task]:
            raise ValueError("trial digest changed")
        for result in outcomes(task, lock, groups[folder / task / "blind"]):
            search = groups[folder / task / "search"]
            result["violations"] = sum(bool(rank(s.trial.metrics)[0]) for s in search[1:])
            results.append(result)
    if next(rows, None) is not None:
        raise ValueError("surplus windows")
    return service, results


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    p.add_argument("--sources", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    if args.output.exists():
        p.error("choose a fresh CSV path")
    service, results = audit(args.folder, args.sources)
    write_csv(service, args.output, results)
