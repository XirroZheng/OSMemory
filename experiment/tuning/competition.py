"""Paired cgroup competition with a hidden background weight and fresh held-out grids."""

import argparse
import json
import random
from pathlib import Path
from statistics import median

from retrieval.tuning import probe_distances, restrict_candidates

from . import measure
from .dataset import check_records, read_stage
from .online import save
from .protocol import GRID, METRICS, REF, block_seeds, config_id, digest, rank, trial_digest, workloads
from .recall import GROUPS
from .scoring import write_csv
from .services import SERVICES

TASKS = ("R23", "R24")
WEIGHTS = ("100", "200")
BLOCKS = (1, 2, 3)


def schedule(stage, cap, seed, tasks=None):
    tasks = TASKS if tasks is None else tasks
    traffic = [t for t in workloads("matrix", cap) if t[0] in tasks]
    configs = (REF,) if stage == "B" else range(len(GRID))
    for block in BLOCKS:
        order, request = block_seeds(seed + 1000 * "ABC".index(stage), block)
        jobs = [(*t, i, w) for t in traffic for i in configs for w in WEIGHTS]
        random.Random(order).shuffle(jobs)
        for task, rate, burst, i, weight in jobs:
            yield weight, (block, task, rate, burst, i, request)


def collect(args, take, stage, seen, *, tasks=None):
    tasks = TASKS if tasks is None else tasks
    captured = {w: {t: [] for t in tasks} for w in WEIGHTS}
    for weight, job in schedule(stage, args.cap, args.seed, tasks):
        root = args.output / stage / weight / "memory"
        try:
            sample = take(*job, root=root, batch_weight=int(weight))
        except Exception as error:
            save(args.output / "failed.json", dict(stage=stage, weight=weight, job=job,
                                                   error=type(error).__name__, detail=str(error)))
            raise
        captured[weight][job[1]].append(sample)

    grids = {}
    for w in WEIGHTS:
        name = "profile" if stage == "B" else "matrix"
        grid, actual = read_stage(args.output / stage / w, tasks, name, args.service, BLOCKS)
        if actual != {t: trial_digest(samples) for t, samples in captured[w].items()}:
            raise ValueError("L3 trial mismatch")
        check_records(grid, args.service, stage, None, seen)
        grids[w] = grid
    return grids


def recommend(sources, probe):
    """Withhold the probe's background weight. The pooled table ignores source identity."""
    if config_id(probe.settings) != REF:
        raise ValueError("unexpected probe")
    gaps = probe_distances(sources, probe, config_key=config_id, groups=GROUPS)
    winners = {w: restrict_candidates(t, t, rank=rank, limit=1).winner for w, t in sources.items()}

    def pooled(i):
        samples = [s.trial.metrics for t in sources.values() for s in t[i].samples]
        return rank({k: median(m[k] for m in samples) for k in METRICS[:3]}), i

    selected = {method: min(gaps, key=lambda w: (sum(gaps[w][k] for k in fields), w))
                for method, fields in (("scores", ("scores",)), ("cpu", ("cpu",)), ("combined", GROUPS))}
    return dict(probe=probe.trial_id, winners=winners, table=min(range(len(GRID)), key=pooled),
                distances=gaps, selected=selected)


def lock(history, probes):
    return [dict(task=t, weight=w, block=s.trial.block,
                 **recommend({k: data[t] for k, data in history.items()}, s.trial))
            for t in TASKS for w in WEIGHTS for s in probes[w][t][REF].samples]


def evaluate(case, table):
    feasible = [e.metrics["p99_ms"] for e in table.values() if not rank(e.metrics)[0]]
    best = min(feasible, default=None)
    w = case["weight"]
    other = next(k for k in WEIGHTS if k != w)
    picks = {**case["selected"], "same": w, "switch": other, "table": None}
    for method, source in picks.items():
        i = case["table"] if source is None else case["winners"][source]
        deficit, p99 = rank(table[i].metrics)
        yield dict(task=case["task"], weight=w, block=case["block"], method=method,
                   source=source, config=i, feasible=int(not deficit), p99_ms=p99, best_ms=best,
                   success=int(not deficit and best is not None and p99 <= best * 1.05))


def run(args):
    seen = set()
    with measure.live(args) as take:
        history = collect(args, take, "A", seen)
        probes = collect(args, take, "B", seen)
        cases = lock(history, probes)
        plan = args.output / "locked.json"
        save(plan, cases)
        grids = collect(args, take, "C", seen)
    if json.loads(plan.read_text()) != cases:
        raise ValueError("retrieval changed after lock")
    rows = [row for c in cases for row in evaluate(c, grids[c["weight"]][c["task"]])]
    write_csv(args.service, args.output / "paired.csv", rows)
    save(args.output / "results.json", dict(lock=digest(cases), paired=rows, digest=digest(rows)))


def summarize(root):
    rows = []
    for service in SERVICES:
        folder = root / service
        env = json.loads((folder / "environment.json").read_text())
        data = json.loads((folder / "results.json").read_text())
        if (env["service"] != service or env["status"] or "trials" not in env
                or digest(json.loads((folder / "locked.json").read_text())) != data["lock"]
                or digest(data["paired"]) != data["digest"]):
            raise ValueError("incomplete or modified competition run")
        rows.extend(dict(service=service, **row) for row in data["paired"])
    by_method = {}
    missing = set()
    for r in rows:
        key = r["service"], r["task"], r["weight"], r["block"]
        if r["best_ms"] is None:
            missing.add(key[:3])
        by_method.setdefault(r["method"], {})[key] = r["success"]
    expected = {(s, t, w, b) for s in SERVICES for t in TASKS for w in WEIGHTS for b in BLOCKS}
    if len(rows) != len(expected) * 6 or any(d.keys() != expected for d in by_method.values()):
        raise ValueError("incomplete competition pairs")
    counts = {m: sum(d.values()) for m, d in by_method.items()}
    paired = {}
    for name, base in (("cpu", "table"), ("combined", "scores"), ("same", "switch")):
        changes = [v - by_method[base][k] for k, v in by_method[name].items()]
        paired[f"{name}-{base}"] = dict(wins=changes.count(1), losses=changes.count(-1),
                                      ties=changes.count(0))
    if (root / "paired.csv").exists():
        raise FileExistsError("competition summary already written")
    write_csv(None, root / "paired.csv", rows)
    save(root / "summary.json", dict(probes=len(by_method["table"]), successes=counts,
                                     paired=paired, no_feasible_target=sorted(missing)))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--summarize", action="store_true")
    p.add_argument("--service", choices=SERVICES)
    p.add_argument("--binary", type=Path)
    p.add_argument("--load", type=Path)
    p.add_argument("--cap", type=int)
    p.add_argument("--seed", type=int)
    p.set_defaults(mode="competition", warm=1, seconds=4)
    args = p.parse_args()
    if args.summarize:
        summarize(args.output)
    else:
        if not all((args.service, args.binary, args.load, args.cap)) or args.seed is None:
            p.error("collection needs --service --binary --load --cap --seed")
        args.binary = args.binary.absolute()
        args.load = args.load.resolve(strict=True)
        run(args)
