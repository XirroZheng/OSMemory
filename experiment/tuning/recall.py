"""Audit archived windows and compare fixed-budget history retrieval without a model."""

import argparse
import json
from collections import Counter
from pathlib import Path

from retrieval.tuning import probe_distances, restrict_candidates

from .dataset import check_records, features
from .evidence import audit_stage
from .online import save, source_bank
from .paired import interval
from .protocol import BLOCKS, METRICS, REF, TEST, config_id, digest, rank
from .reuse import hit
from .scoring import baselines, threshold, write_csv
from .services import SERVICES

GROUPS = {"scores": METRICS[:3], "cpu": METRICS[3:]}
METHODS = {
    "table": ("load",), "table_cpu": ("load", "cpu"),
    "scores": ("load", "scores"), "scores_cpu": ("load", "scores", "cpu"),
    "cpu": ("cpu",),
}
POOLS = ("unseen", "repeat")


def retrieve(history, probe, pool):
    """No target in the unseen bank, including for scaling or building consensus."""
    if pool not in POOLS or config_id(probe.settings) != REF:
        raise ValueError("unexpected pool or reference setting")
    bank = {w: t for w, t in history.items() if pool == "repeat" or w != probe.workload}
    distances = probe_distances(bank, probe, config_key=config_id, groups=GROUPS)
    rates = [features(t)["rate"] for t in bank.values()]
    span = max(rates) - min(rates)
    candidates = {}
    for w, table in bank.items():
        f = features(table)
        delta = abs(f["rate"] - probe.features["rate"])
        rate = min(1, delta / span) if span else 0
        distances[w]["load"] = (rate + (f["burst"] != probe.features["burst"])) / 2
        candidates[w] = list(restrict_candidates(table, table, rank=rank, limit=3).rows)

    selected = {}
    for method, fields in METHODS.items():
        def distance(w):
            return sum(distances[w][k] for k in fields), w

        selected[method] = min(bank, key=distance)
    consensus = baselines(bank, probe.features, start=None)["mean_rank"][:3]
    return dict(pool=pool, service=probe.features["service"], task=probe.workload,
                block=probe.block, probe=probe.trial_id, distances=distances,
                candidates=candidates, selected=selected, consensus=consensus)


def evaluate(case, grid):
    limit = threshold(grid, 0.05)
    good = {i for i, row in grid.items() if hit(row.metrics, limit)}
    candidates = case["candidates"]
    hits = [v[0] in good for v in candidates.values()]
    for method, source in {**case["selected"], "consensus": None}.items():
        order = case["consensus"] if source is None else candidates[source]
        deficit, p99 = rank(grid[order[0]].metrics)
        yield dict(pool=case["pool"], service=case["service"], task=case["task"],
                   block=case["block"], method=method, source=source, config=order[0],
                   top1=int(order[0] in good), top3=int(bool(good.intersection(order))),
                   feasible=int(not deficit), p99_ms=p99, ratio=p99 / (limit / 1.05),
                   good_sources=sum(hits), sources=len(hits))


def compare(index, method, control):
    delta = Counter()
    wins = losses = changed = moved = 0
    for key, row in index[method].items():
        base = index[control][key]
        d = row["top1"] - base["top1"]
        delta[key[:2]] += d
        wins += d > 0
        losses += d < 0
        moved += row["source"] != base["source"]
        changed += row["config"] != base["config"]
    groups = {s: [d for (service, _), d in delta.items() if s == service] for s in SERVICES}
    lo, hi = interval(groups.values())
    n = len(index[method])
    return dict(source_changes=moved, config_changes=changed, wins=wins, losses=losses,
                delta_pp=100 * (wins - losses) / n, interval_pp=[100 * lo / n, 100 * hi / n],
                net_by_service={s: sum(g) for s, g in groups.items()},
                targets_won=sum(d > 0 for d in delta.values()),
                targets_lost=sum(d < 0 for d in delta.values()))


def summarize(rows):
    index = {m: {} for m in (*METHODS, "consensus")}
    for row in rows:
        key = row["service"], row["task"], row["block"]
        index[row["method"]][key] = row
    expected = {(s, w, b) for s in SERVICES for w in TEST for b in BLOCKS["validation"]}
    if len(rows) != len(expected) * len(index) or any(d.keys() != expected for d in index.values()):
        raise ValueError("incomplete paired coverage")
    counts = {m: {k: sum(r[k] for r in d.values()) for k in ("top1", "top3", "feasible")}
              for m, d in index.items()}
    support = Counter()
    for (_, _, b), r in index["table"].items():
        if b == BLOCKS["validation"][0]:
            n = r["good_sources"]
            support["none" if not n else "all" if n == r["sources"] else "mixed"] += 1
    return dict(cases=len(expected), counts=counts, source_winner_support_targets=support,
                added_cpu={m: compare(index, m + "_cpu", m) for m in ("table", "scores")})


def run(archive, out, heldout=None):
    """Reconstruct the A/B lock before any access to C. Audit each stage only once."""
    seen, inputs, audits, cases = set(), {}, {}, []

    def read(root, service, stage, label):
        folder = root / service / stage
        tables, env = source_bank(folder, service, stage=stage)
        check_records(tables, service, stage, None, seen)
        key = f"{service}/{label}"
        inputs[key] = digest(env)
        if heldout is None or label == "C":
            audits[key] = audit_stage(folder, service, tables)
            print(key, audits[key], flush=True)
        return tables, env

    specs, seeds = {}, {}
    for service in SERVICES:
        a, ae = read(archive, service, "matrix", "A")
        b, be = read(archive, service, "validation", "B")
        seeds[service] = {ae["seed"], be["seed"]}
        specs[service] = {w: features(a[w]) for w in TEST}
        if len(seeds[service]) != 2 or any(features(b[w]) != specs[service][w] for w in TEST):
            raise ValueError("incompatible A/B inputs")
        cases.extend(retrieve(a, sample.trial, pool) for w in TEST
                     for sample in b[w][REF].samples for pool in POOLS)

    lock = out / "retrieval.json"
    plan = dict(inputs=inputs.copy(), cases=cases)
    if heldout is None:
        out.mkdir()
        save(out / "audit_ab.json", audits)
        save(lock, plan)
        return
    if json.loads(lock.read_text()) != plan:
        raise ValueError("retrieval lock changed")

    grids = {}
    for service in SERVICES:
        grid, env = read(heldout, service, "validation", "C")
        if env["seed"] in seeds[service] or any(features(grid[w]) != specs[service][w] for w in TEST):
            raise ValueError("incompatible C input")
        grids[service] = grid
    save(out / "audit_c.json", audits)
    rows = [r for case in cases for r in evaluate(case, grids[case["service"]][case["task"]])]
    write_csv(None, out / "paired.csv", rows)
    results = {p: summarize([r for r in rows if r["pool"] == p]) for p in POOLS}
    save(out / "summary.json", dict(inputs=inputs, lock=digest(plan), results=results))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--heldout", type=Path, help="score a frozen retrieval against C")
    args = p.parse_args()
    run(args.archive, args.output, args.heldout)
