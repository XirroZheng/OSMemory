"""Decide whether a shared, once-probed configuration is worth reusing."""

import argparse
import json
import random
from collections import defaultdict
from pathlib import Path
from statistics import mean

from client import load_model
from retrieval.tuning import matched_sources

from .dataset import check_records, features
from .online import save, source_bank
from .protocol import BLOCKS, GRID, METRICS, PATTERNS, TEST, digest, rank
from .replay import run
from .scoring import threshold
from .services import SERVICES

ARMS = ("current", "source", "self", "pair", "spread", "cpu")
BLOCK_IDS = BLOCKS["validation"]


def order(table):
    return sorted(table, key=lambda i: (rank(table[i].metrics), i))


def hit(metrics, limit):
    deficit, latency = rank(metrics)
    return not deficit and latency <= limit


def path(a, candidate):
    """One shared probe, then the three highest-ranked remaining settings from A."""
    return [candidate] + [i for i in order(a) if i != candidate][:3]


def sample(row, block):
    return next(x.trial for x in row.samples if x.trial.block == block)


def question(arm, sources, a, candidate, probe, reverse):
    """The caller can pass only one B trial. The other B results are unavailable here."""
    if arm not in ARMS:
        raise ValueError("unknown evidence condition")
    f = probe.features
    actions = ["reuse", "explore"]
    if reverse:
        actions.reverse()
    choices = dict(zip(("A01", "A02"), actions, strict=True))
    lines = [
        f"{f['service']}, {f['rate']} GET/s, {PATTERNS[f['burst']]}. A service and a busy batch "
        "job share one logical CPU. Batch weight 100, uncapped. Settings are "
        "CPU period ms / weight / quota percent. There are 36 settings.",
        "Should we reuse the probed setting? Reuse if its fresh median p99 is likely "
        "within 5% of the best feasible setting; otherwise explore three more settings. "
        "Feasible means on-time >=99% (100ms deadline) and batch progress p05 >=3500. "
        "Give equal importance to catching poor settings and avoiding needless exploration.",
        "Columns: setting p99_ms ontime_pct batch_p05 [throttled_pct pressure_pct].",
    ]
    evidence = {"probe": probe.trial_id, "history": []}

    def row(i, metrics, state):
        cols = METRICS if state else METRICS[:3]
        return "/".join(map(str, GRID[i])) + " " + " ".join(f"{metrics[k]:.6f}" for k in cols)

    lines.append("Current single probe: " + row(candidate, probe.metrics, True))
    if arm != "current":
        table = sources if arm == "source" else a
        n = len(table[candidate].samples)
        rate = features(table)["rate"]
        lines.append(f"Past same service and pattern at {rate} GET/s. Medians of {n} windows.")
        items = [("Probed setting", candidate)]
        if arm in ("pair", "spread", "cpu"):
            items.append(("Best past alternative among the other 35", path(a, candidate)[1]))
        for title, i in items:
            old = table[i]
            lines.append(title + ": " + row(i, old.metrics, arm == "cpu"))
            evidence["history"].extend(x.trial.trial_id for x in old.samples)
            if arm == "spread":
                lines.append("Individual p99_ms: " + " ".join(
                    f"{x.trial.metrics['p99_ms']:.6f}" for x in old.samples
                ))
    lines.append(" ".join(f"{label}={action}" for label, action in choices.items()))
    lines.append("Respond only with FINAL=A01 or FINAL=A02.")
    return "\n".join(lines), choices, evidence


def load_grids(root):
    """Load only the historical and feedback grids, without selecting a starting point."""
    cases, inputs, seen = {}, {}, set()
    for service in SERVICES:
        (past, ae), (feedback, be) = [
            source_bank(root / service / name, service, stage=name)
            for name in ("matrix", "validation")
        ]
        for table, env in ((past, ae), (feedback, be)):
            check_records(table, service, env["stage"], None, seen)
        if ae["seed"] == be["seed"]:
            raise ValueError("reused seed")
        inputs[service] = ae, be
        for task in TEST:
            a, b = past[task], feedback[task]
            if features(a) != features(b):
                raise ValueError("different traffic")
            for block in BLOCK_IDS:
                cases[service, task, block] = a, b
    return cases, inputs, seen


def prepare(root):
    grids, inputs, seen = load_grids(root)
    cases, queries, manifests = {}, {}, {}
    for service in SERVICES:
        bank, se = source_bank(root / service / "sources", service)
        check_records(bank, service, "sources", None, seen)
        if se["seed"] in {env["seed"] for env in inputs[service]}:
            raise ValueError("reused seed")
        manifests[service] = [digest(e) for e in (se, *inputs[service])]
        for task in TEST:
            a, b = grids[service, task, BLOCK_IDS[0]]
            matched = matched_sources(bank, rank=rank, **features(a))
            (near, info), = matched["near"].items()
            far = next(iter(matched["far"].values())).winner
            for block in BLOCK_IDS:
                key = service, task, block
                cases[key] = a, b, info.winner, far
                probe = sample(b[info.winner], block)
                reverse = (SERVICES.index(service) * len(TEST) + TEST.index(task) + block) % 2 == 0
                for arm in ARMS:
                    queries[(*key, arm)] = question(arm, bank[near], a, info.winner, probe, reverse)
    return queries, cases, manifests


def rules(a, candidate, far, probe):
    limit = threshold(a, 0.05)
    return {
        "always_reuse": True,
        "always_explore": False,
        "feasible_now": not rank(probe)[0],
        "agree": candidate == far,
        "prior_gap": hit(a[candidate].metrics, limit),
        "probe_vs_best": hit(probe, limit),
        "probe_vs_self": hit(probe, 1.05 * a[candidate].metrics["p99_ms"]),
    }


def score(cases, choices, heldout):
    rows, missed = [], []
    for key, (a, b, i, far) in sorted(cases.items()):
        service, task, block = key
        c = heldout[service][task]
        if features(c) != features(a):
            raise ValueError("scoring workload changed")
        decisions = {k: choices["model", (*key, k), 1] for k in ARMS}
        missing = [arm for arm, decision in decisions.items() if decision is None]
        if missing:
            missed.append([*key, missing])
            continue
        reuse = {arm: decision == "reuse" for arm, decision in decisions.items()}
        trial = {j: sample(b[j], block).metrics for j in path(a, i)}
        reuse.update(rules(a, i, far, trial[i]))
        deploy = min(trial, key=lambda j: rank(trial[j]))
        limit = threshold(c, 0.05)
        good = hit(c[i].metrics, limit)
        for method, stop in reuse.items():
            chosen = i if stop else deploy
            metrics = c[chosen].metrics
            rows.append(dict(service=service, task=task, block=block, method=method,
                             candidate=i, acceptable=int(good), reuse=int(stop),
                             trials=1 if stop else 4, deploy=chosen,
                             feasible=int(not rank(metrics)[0]), success=int(hit(metrics, limit)),
                             p99_ms=metrics["p99_ms"], ratio=metrics["p99_ms"] / (limit / 1.05)))
    return rows, missed


def summary(rows):
    groups = defaultdict(lambda: defaultdict(list))
    for r in rows:
        groups[r["method"]][r["service"], r["task"]].append(r)
    result = {}
    for method, targets in groups.items():
        if len(targets) != len(SERVICES) * len(TEST):
            raise ValueError("incomplete target coverage")

        def avg(field, label=None):
            return mean(mean(r[field] for r in group) for group in targets.values()
                        if label is None or group[0]["acceptable"] == label)

        bad_reuse, unnecessary = avg("reuse", 0), 1 - avg("reuse", 1)
        result[method] = dict(missed_failure=bad_reuse, extra_exploration=unnecessary,
                              balanced_accuracy=1 - (bad_reuse + unnecessary) / 2,
                              reuse=avg("reuse"), trials=avg("trials"), success=avg("success"),
                              feasible=avg("feasible"), worst=max(r["ratio"] for r in rows if r["method"] == method))
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["infer", "score"])
    p.add_argument("archive", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--heldout", type=Path)
    args = p.parse_args()
    infer = args.action == "infer"
    if infer == bool(args.heldout):
        p.error("provide --heldout only for scoring")
    queries, cases, manifests = prepare(args.archive)
    out = args.output
    results = run(out, queries, {"model": load_model()} if infer else None, workers=4, passes=(1,))
    lock = dict(inputs=manifests, responses=digest(sorted(results.items())), log=digest([
        json.loads(f.read_text()) for f in sorted(out.glob("*-model-1.json"))
    ]))
    if infer:
        save(out / "locked.json", lock)
        return
    if json.loads((out / "locked.json").read_text()) != lock:
        raise ValueError("decisions differ from lock")
    grids, ids = {}, {}
    for s in SERVICES:
        folder = args.heldout / s / "validation"
        table, env = source_bank(folder, s, stage="validation")
        if digest(env) in manifests[s]:
            raise ValueError("cannot grade on a feedback grid")
        grids[s], ids[s] = table, digest(env)
    rows, missed = score(cases, results, grids)
    if not rows:
        raise ValueError("no paired observations")
    save(out / "scores.json", dict(grids=ids, missing=missed, summary=summary(rows), rows=rows))


if __name__ == "__main__":
    main()
