"""Compare a fixed historical recommendation with the best still untried setting on a returning load."""

import argparse
import json
import random
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from math import exp, log
from pathlib import Path
from statistics import fmean, geometric_mean

from client import load_model
from interface.tuning import render_history
from retrieval.tuning import aggregate, restrict_candidates

from .dataset import features
from .deployment import check_decision, compare, reconstruct
from .measure import live
from .online import (
    BLOCK_IDS,
    INSTRUCTIONS,
    NO_HISTORY,
    STEPS,
    check_live,
    decide,
    displayed_rank,
    menu_labels,
    question,
    read,
    requests,
    retest_order,
    save,
    source_bank,
)
from .protocol import TEST, TRANSITIONS, config_id, digest, rank, starting_configs
from .search import describe, values
from .services import SERVICES

ARMS = ("current", "fixed", "untried")
TRANSPORT_WAITS = [5, 15, 30, 60]


def history(arm, task, table, labels, seen):
    """Both retrieval arms have the same first recommendation and the same one-row budget."""
    if arm == "current":
        return NO_HISTORY
    exclude = seen if arm == "untried" else seen[:1]
    selected = restrict_candidates(table, table.keys() - set(exclude), rank=rank, limit=1)
    text, trace = render_history(
        {task: selected}, labels=labels, describe=lambda _: describe(table), values=values
    )
    return "Historical recommendation (*) from this workload, medians of 5 past trials:\n" + text, trace


def study(bank, service, seed, models):
    models = {p: spec | {"transport_waits": TRANSPORT_WAITS} for p, spec in models.items()}
    sources, env = source_bank(bank / "sources", service)
    past, old = source_bank(bank / "matrix", service, stage="matrix")
    if any(env[k] != old[k] for k in ("version", "cap", "kernel", "boot", "seconds", "warm", "sha256")):
        raise ValueError("incompatible history archives")
    tasks = list(TEST)
    random.Random(seed).shuffle(tasks)
    plan = {
        "service": service,
        "seed": seed,
        "cap": env["cap"],
        "tasks": tasks,
        "source_digest": digest(env),
        "history_digest": digest(old),
        "models": models,
        "arms": list(ARMS),
        "steps": STEPS,
        "blocks": list(BLOCK_IDS),
    }
    return plan, sources, past, env


def episode(folder, task, plan, sources, table, take, clients=None):
    """Each step is a request barrier followed by serialized writes in randomized order."""
    service = plan["service"]
    seed = plan["seed"] + 1000 * TEST.index(task)
    labels = menu_labels(seed)
    previous, pct, burst = TRANSITIONS[task]
    rate = plan["cap"] * pct // 100
    start = starting_configs(sources)[task]
    prior = features(sources[previous])
    case = folder / task
    if clients is not None:
        case.mkdir()
    take(0, task, rate, burst, start, seed, prior=(prior["rate"], prior["burst"]), root=case / "start")
    initial = read(case / "start", service, task)
    if len(initial) != 1 or config_id(initial[0].trial.settings) != start:
        raise ValueError("invalid starting observation")

    models = plan["models"]
    paths = {f"{p}.{a}": (p, a) for p, a in product(sorted(models), ARMS)}
    routes = {key: [] for key in paths}
    deploy, failures = {}, {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for step in range(1, STEPS + 2):
            final = step > STEPS
            order = list(paths)
            random.Random(seed + 50 + step).shuffle(order)
            jobs = {}
            for key in order:
                if key in failures:
                    continue
                profile, arm = paths[key]
                own = read(case / key, service, task) if step > 1 else []
                trials = initial + [s for s in own if s.trial.block < step]
                seen = [config_id(s.trial.settings) for s in trials]
                if seen != [start, *routes[key]] or [s.trial.block for s in trials] != list(range(step)):
                    raise ValueError("history differs from the measured path")
                past = NO_HISTORY if final else history(arm, task, table, labels, seen)
                query = question(service, rate, burst, labels, past, trials, final)
                client = clients[profile] if clients is not None else None
                jobs[key] = pool.submit(decide, case / f"{key}-{step}.json", query, models[profile], client)
            choices = {key: job.result() for key, job in jobs.items()}
            for key, choice in choices.items():
                if choice is None:
                    failures[key] = step
                elif final:
                    deploy[key] = choice
                else:
                    take(step, task, rate, burst, choice, seed + step, root=case / key)
                    routes[key].append(choice)

    # The rule consumes no model calls. Only its selected configurations enter the blind pool.
    order = restrict_candidates(table, table, rank=rank)
    rule = [i for i in order.rows if i != start][:STEPS]
    lock = {
        "start": start,
        "tried": routes,
        "deploy": deploy,
        "failures": failures,
        "rule": rule,
        "winner": order.winner,
    }
    path = case / "deployment.json"
    if clients is not None:
        save(path, lock)
    elif json.loads(path.read_text()) != lock:
        raise ValueError("deployment changed")
    configs = {start, *rule}.union(*routes.values())
    for block, choice, trial_seed in retest_order(configs, seed):
        take(block, task, rate, burst, choice, trial_seed, root=case / "blind")
    return lock


def recommendation_use(arm, route, ranked):
    """With four distinct trials the next eligible row is always within the top four."""
    for j, actual in enumerate(route):
        previous = route[:j]
        shown = ranked[0] if arm == "fixed" else next(i for i in ranked if i not in previous)
        yield "already_tried" if shown in previous else "followed" if shown == actual else "ignored"


def outcomes(case, lock, groups):
    task = case.name
    grid = aggregate(groups[case / "blind"], config_key=config_id, blocks=BLOCK_IDS)[task]
    scores = {i: e.metrics for i, e in grid.items()}
    start = lock["start"]
    for key, route in (lock["tried"] | {"rule.top4": lock["rule"]}).items():
        profile, arm = key.split(".")
        identity = {"task": task, "profile": profile, "arm": arm, "failed_at": lock["failures"].get(key)}
        if identity["failed_at"]:
            yield identity
            continue
        own = groups.get(case / key, ())
        chosen = lock["winner"] if key == "rule.top4" else lock["deploy"][key]
        best = min([start, *route], key=lambda i: rank(scores[i]))
        latency = [scores[i]["p99_ms"] for i in route]
        current = min([*groups[case / "start"], *own], key=lambda s: displayed_rank(s.trial.metrics))
        yield {
            **identity,
            "start": start,
            **{f"step{j}": i for j, i in enumerate(route, 1)},
            "recommendations": list(recommendation_use(arm, route, lock["rule"]))
            if arm in ("fixed", "untried")
            else [],
            "worst_ms": max(latency),
            "geomean_ms": geometric_mean(latency),
            "observed_worst_ms": max((s.trial.metrics["p99_ms"] for s in own), default=None),
            "losses": sum(compare(scores[i], scores[start]) == "loss" for i in route),
            "violations": sum(bool(rank(s.trial.metrics)[0]) for s in own) if own else None,
            "infeasible": sum(bool(rank(scores[i])[0]) for i in route),
            "deploy": chosen,
            "p99_ms": scores[chosen]["p99_ms"],
            "feasible": int(not rank(scores[chosen])[0]),
            "best": best,
            "best_p99_ms": scores[best]["p99_ms"],
            "vs_best": compare(scores[chosen], scores[best]),
            "vs_start": compare(scores[chosen], scores[start]),
            "vs_rule": compare(scores[chosen], scores[lock["winner"]]),
            "current_min": config_id(current.trial.settings) if own else None,
            **{
                f"vs_{a}": compare(scores[chosen], scores[lock["deploy"][f"{profile}.{a}"]])
                if f"{profile}.{a}" in lock["deploy"]
                else None
                for a in ARMS
            },
        }


def audit(folder, bank):
    env = json.loads((folder / "environment.json").read_text())
    saved = json.loads((folder / "plan.json").read_text())
    models = saved["models"]
    plan, sources, past, _ = study(bank, env["service"], env["seed"], models)
    if (
        plan != saved
        or env["status"]
        or env["stage"] != "online"
        or env["cap"] != plan["cap"]
        or set(env["trials"]) != set(plan["tasks"])
        or any(
            m["instructions"] != INSTRUCTIONS or m["protocol"] != "chat_completions"
            for m in models.values()
        )
    ):
        raise ValueError("unexpected recurrence plan")

    def replay(task, check):
        return episode(folder, task, plan, sources, past[task], check)

    rows = []
    for task, lock, groups, windows in reconstruct(folder, env, plan["tasks"], replay):
        case = folder / task
        offset = 0
        for step in range(1, STEPS + 2):
            for key in lock["tried"]:
                if lock["failures"].get(key, step) >= step:
                    check_decision(case / f"{key}-{step}.json", windows[offset][1], windows[offset + 1][0])
            offset += sum(len(route) >= step for route in lock["tried"].values())
        rows.extend(outcomes(case, lock, groups))
    return env["service"], rows


def paired_ratio(groups):
    """Bootstrap whole service/workload switches. Each value is one model-averaged log ratio."""
    rng = random.Random(86000)
    n = sum(map(len, groups))
    if not n:
        return None
    draws = sorted(sum(sum(rng.choices(group, k=len(group))) for group in groups) / n for _ in range(20000))
    return [round(exp(x), 4) for x in (sum(map(sum, groups)) / n, draws[499], draws[19499])]


def summary(rows):
    """Untried versus each reference, preserving all model pairs in each scenario."""
    paths = {(r["service"], r["task"], r["profile"], r["arm"]): r for r in rows}
    models = sorted({p for _, _, p, a in paths if a in ARMS})
    cases = list(product(SERVICES, TEST))
    if len(paths) != len(rows) or len(rows) != len(cases) * (len(ARMS) * len(models) + 1):
        raise ValueError("expected one route per service, switch, model and condition")

    complete = {
        (s, t): [m for m in models if all(not paths[s, t, m, a].get("failed_at") for a in ARMS)]
        for s, t in cases
    }
    pairs = [(s, t, m) for (s, t), group in complete.items() for m in group]

    def ratio(logs):
        return round(exp(fmean(logs)), 4) if logs else None

    def comparison(ref):
        def contrast(s, t, m, field="worst_ms"):
            a = paths[s, t, m, "untried"]
            b = paths[s, t, "rule" if ref == "top4" else m, ref]
            return log(a[field] / b[field])

        def switches(service, field="worst_ms", required=()):
            return [
                fmean(contrast(service, t, m, field) for m in required or available)
                for t in TEST
                if (available := complete[service, t]) and all(m in available for m in required)
            ]

        def subset(required):
            return [switches(s, required=required) for s in SERVICES]

        groups = [switches(s) for s in SERVICES]
        fields = ["geomean_ms", "p99_ms"]
        if ref != "top4":
            fields.append("observed_worst_ms")
        report = {
            "worst_ratio_and_ci": paired_ratio(groups),
            "all_models_ratio_and_ci": paired_ratio(subset(models)),
            "worst_ratio_by_model": {
                m: ratio([contrast(s, t, m) for s, t in cases if m in complete[s, t]]) for m in models
            },
            "worst_ratio_by_service": {s: ratio(g) for s, g in zip(SERVICES, groups, strict=True)},
            "secondary_ratios": {k: ratio([x for s in SERVICES for x in switches(s, k)]) for k in fields},
            "deployment": Counter(
                paths[s, t, m, "untried"]["vs_rule" if ref == "top4" else "vs_" + ref] for s, t, m in pairs
            ),
        }

        if ref == "fixed" and len(models) > 1:
            report["omitting_model"] = {}
            for omitted in models:
                kept = subset([m for m in models if m != omitted])
                report["omitting_model"][omitted] = {
                    "switches": sum(map(len, kept)),
                    "worst_ratio_and_ci": paired_ratio(kept),
                }
        return report

    result = {ref: comparison(ref) for ref in ("fixed", "current", "top4")}
    result["coverage"] = {
        "switches": sum(bool(g) for g in complete.values()),
        "all_models": sum(len(g) == len(models) for g in complete.values()),
        "pairs_by_model": {m: sum(m in g for g in complete.values()) for m in models},
        "failed_paths": Counter(f"{r['profile']}.{r['arm']}" for r in rows if r.get("failed_at")),
    }
    for arm in ARMS:
        selected = [paths[s, t, m, arm] for s, t, m in pairs]
        result["counts/" + arm] = {
            "paths": len(selected),
            "trial_violations": sum(r["violations"] for r in selected),
            "blind_infeasible": sum(r["infeasible"] for r in selected),
            "slower_than_start": sum(r["losses"] for r in selected),
            "deployment_infeasible": sum(not r["feasible"] for r in selected),
            "deployment_errors": sum(r["vs_best"] == "loss" for r in selected),
            "same_as_observed_best": sum(r["deploy"] == r["current_min"] for r in selected),
            "recommendations_by_step": [
                Counter(values) for values in zip(*(r["recommendations"] for r in selected), strict=True)
            ],
        }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "score"))
    parser.add_argument("output", type=Path)
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--service", choices=SERVICES)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--load", type=Path)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--profiles", nargs="+")
    args = parser.parse_args()
    if args.action == "score":
        rows, protocol = [], set()
        for service in SERVICES:
            folder = args.output / service
            actual, data = audit(folder, args.bank / service)
            plan = json.loads((folder / "plan.json").read_text())
            env = json.loads((folder / "environment.json").read_text())
            protocol.add((env["git"], env["kernel"], env["python"], env["boot"], digest(plan["models"])))
            if actual != service or len(protocol) != 1:
                raise ValueError("different experiments or model settings")
            rows.extend(dict(service=service, **r) for r in data)
        print(json.dumps(summary(rows), indent=2))
        return
    if not all((args.service, args.binary, args.load, args.seed, args.profiles)):
        parser.error("live run requires service, binary, load, seed and profiles")
    if not 0 < args.seed < 2**32 - 10000:
        parser.error("unexpected seed")
    clients = {name: load_model(name) for name in args.profiles}
    plan, sources, past, env = study(args.bank / args.service, args.service, args.seed, requests(clients))
    args.mode, args.cap, args.seconds, args.warm = "online", env["cap"], 4, 1
    args.binary, args.load = args.binary.absolute(), args.load.resolve(strict=True)
    args.output = args.output.resolve() / args.service
    args.output.mkdir()
    save(args.output / "plan.json", plan)
    with live(args) as take:
        check_live(args, env)
        for task in plan["tasks"]:
            print("BEGIN", task, flush=True)
            episode(args.output, task, plan, sources, past[task], take, clients)
            print("END", task, flush=True)


if __name__ == "__main__":
    main()
