"""Real, matched, four-trial searches. No target table exists at decision time."""

import argparse
import json
import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from client import load_model
from interface.tuning import render_history, render_trials
from memory import MemoryReader
from retrieval.tuning import matched_sources

from .dataset import features, read_stage
from .measure import live
from .protocol import (
    BLOCKS,
    GRID,
    OBJECTIVE,
    PATTERNS,
    TEST,
    TRAIN,
    TRANSITIONS,
    config_id,
    digest,
    rank,
    starting_configs,
    workloads,
)
from .search import ask, decode, describe, values
from .services import SERVICES

ARMS = ("current", "near", "far")
STEPS = 4
BLOCK_IDS = (1, 2, 3, 4, 5)
INSTRUCTIONS = "Use only the supplied evidence. Return exactly one allowed label in the requested format."


def save(path, value):
    with path.open("x") as file:
        json.dump(value, file, sort_keys=True, allow_nan=False, indent=2)


def source_bank(folder, service):
    """Only the original source archive is eligible. No old target files are opened."""
    env = json.loads((folder / "environment.json").read_text())
    if env["stage"] != "sources" or env["service"] != service or env["status"]:
        raise ValueError("expected a clean source archive for this service")
    tables, actual = read_stage(folder, TRAIN, "sources", service, BLOCKS["sources"])
    if actual != env["trials"]:
        raise ValueError("source archive changed")
    for name, rate, burst in workloads("sources", env["cap"]):
        if features(tables[name]) != {"service": service, "rate": rate, "burst": burst}:
            raise ValueError("wrong source traffic")
    return tables, env


def read(root, service, task):
    samples = MemoryReader(root).trials(experiment=service, workloads=[task], objective=OBJECTIVE)
    return sorted(samples, key=lambda s: s.trial.block)


def conditions(sources, service, task, cap, seed):
    rate, burst = {w: (r, b) for w, r, b in workloads("profile", cap)}[task]
    matches = matched_sources(sources, service=service, rate=rate, burst=burst, rank=rank)
    order = list(range(len(GRID)))
    random.Random(seed).shuffle(order)
    labels = {i: f"A{j:02d}" for j, i in enumerate(order, 1)}
    past = {"current": ("", [])}
    for arm, selected in matches.items():
        text, evidence = render_history(
            selected, labels=labels, describe=lambda w: describe(sources[w]), values=values
        )
        past[arm] = ("Prior workload winner (*), medians of 3 trials:\n" + text, evidence)
    return rate, burst, labels, past


def question(service, rate, burst, labels, history, trials, final):
    text, trace = render_trials(trials, labels=labels, config_key=config_id, values=values)
    seen = {row["config"] for row in trace}
    allowed = {label: i for i, label in labels.items() if (i in seen) == final}
    menu = " ".join(f"{label}={'/'.join(map(str, GRID[i]))}" for i, label in labels.items())
    action = (
        "Exploration is over. Select ONE tested setting for actual deployment, including the initial option."
        if final
        else f"Choose ONE untried setting for physical trial {len(trials)} of {STEPS}."
    )
    lines = [
        (
            f"Tune {service} at {rate} GET/s {PATTERNS[burst]} after a load change. "
            "The service and a busy batch job share one logical CPU in sibling cgroups. "
            "Batch weight 100, uncapped. In each 200ms cycle steady is uniform, burst runs "
            "at 3x mean for 40ms then 0.5x, pulse at 2x for 50ms then 2/3x."
        ),
        (
            "Minimize p99 latency subject to ontime >=99% (100ms deadline) and "
            "batch >=3500 (5th percentile work per 100ms). After four trials you must "
            "deploy one measured setting. Fresh runs will evaluate that choice."
        ),
        "Menu label=period_ms/weight/quota_pct of one CPU: " + menu,
        "Columns: label p99_ms ontime_pct batch.",
        history[0],
        "Current workload, initial measurement then your physical trials in order:",
        text,
        action,
        "Allowed labels: " + " ".join(allowed),
        "Respond only with FINAL=Axx.",
    ]
    return "\n".join(filter(None, lines)), allowed, {"source": history[1], "measured": trace}


def decide(path, query, request, client):
    """On audit, consume the exact replies without a client. Fail closed on mismatched evidence."""
    prompt, allowed, evidence = query
    record = {"prompt": prompt, "evidence": evidence, "attempts": []}
    saved = json.loads(path.read_text()) if client is None else None
    for n in range(2):
        reply = ask(client, prompt, request) if client is not None else saved["attempts"][n]["reply"]
        label, error = decode({"menu": allowed, "start": None}, {}, reply, request["expected_model"])
        record["attempts"].append({"reply": reply, "error": error})
        if error == "http_error" and reply.get("status") in {401, 402, 403, 404}:
            if client is not None:
                save(path, record)
            raise RuntimeError(f"model service unavailable (HTTP {reply['status']})")
        if not error:
            break
    if client is not None:
        save(path, record)
    elif record != saved:
        raise ValueError(f"decision replay disagrees at {path}")
    return allowed.get(label)


def retests(lock, seed):
    """Each block shares a new traffic seed. One configuration gets just one outcome per block."""
    pool = set(lock["deploy"].values())
    for choices in lock["tried"].values():
        pool.update(choices)
    for block in BLOCK_IDS:
        configs = sorted(pool)
        random.Random(seed + 100 + block).shuffle(configs)
        for i in configs:
            yield block, i, seed + 200 + block


def episode(root, task, plan, sources, take, client):
    service, cap = plan["service"], plan["cap"]
    seed = plan["seed"] + 1000 * TEST.index(task)
    rate, burst, labels, past = conditions(sources, service, task, cap, seed)
    start = starting_configs(sources)[task]
    prior = features(sources[TRANSITIONS[task][0]])
    case = root / task
    if client is not None:
        case.mkdir()
    take(0, task, rate, burst, start, seed, prior=(prior["rate"], prior["burst"]), root=case / "start")
    initial = read(case / "start", service, task)
    if len(initial) != 1 or config_id(initial[0].trial.settings) != start:
        raise ValueError("invalid starting observation")
    deploy = {"start": start, **{f"rule_{a}": past[a][1][0]["config"] for a in ("near", "far")}}
    tried = {arm: [] for arm in ARMS}
    failures = {}
    with ThreadPoolExecutor(max_workers=len(ARMS)) as pool:
        for step in range(1, STEPS + 2):
            final = step > STEPS
            order = list(ARMS)
            random.Random(seed + 50 + step).shuffle(order)
            jobs = {}
            for arm in order:
                if arm in failures:
                    continue
                own = read(case / arm, service, task) if step > 1 else []
                previous = [s for s in own if s.trial.block < step]
                if [s.trial.block for s in previous] != list(range(1, step)) or [
                    config_id(s.trial.settings) for s in previous
                ] != tried[arm]:
                    raise ValueError("unexpected feedback history")
                query = question(service, rate, burst, labels, past[arm], initial + previous, final)
                jobs[arm] = pool.submit(decide, case / f"{arm}-{step}.json", query, plan["request"], client)
            # Collect every answer before measuring so inference never overlaps a timed window.
            choices = {a: job.result() for a, job in jobs.items()}
            if choices and all(choice is None for choice in choices.values()):
                raise RuntimeError("no valid decisions in this step")
            for arm, choice in choices.items():
                if choice is None:
                    failures[arm] = step
                    deploy[arm] = start
                elif final:
                    deploy[arm] = choice
                else:
                    take(step, task, rate, burst, choice, seed + step, root=case / arm)
                    tried[arm].append(choice)
    lock = {"deploy": deploy, "tried": tried, "failures": failures}
    path = case / "deployment.json"
    if client is not None:
        save(path, lock)
    elif json.loads(path.read_text()) != lock:
        raise ValueError("deployment changed")
    for block, i, trial_seed in retests(lock, seed):
        take(block, task, rate, burst, i, trial_seed, root=case / "blind")
    return lock


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--sources", type=Path, required=True)
    p.add_argument("--service", choices=SERVICES, required=True)
    p.add_argument("--binary", type=Path, required=True)
    p.add_argument("--load", type=Path, required=True)
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--expected-model", required=True)
    p.add_argument("--profile", default="main")
    args = p.parse_args()
    args.binary, args.load = args.binary.absolute(), args.load.resolve(strict=True)
    args.output = args.output.resolve()
    sources, env = source_bank(args.sources, args.service)
    args.mode, args.cap, args.seconds, args.warm = "online", env["cap"], 4, 1
    client = load_model(args.profile)
    if client.model != args.expected_model or not 0 < args.seed < 2**32 - 10000:
        p.error("unexpected model or seed")
    request = {
        "expected_model": client.model,
        "protocol": client.protocol,
        "endpoint": client.endpoint_sha256,
        "instructions": INSTRUCTIONS,
        "effort": client.reasoning_effort,
        "timeout": 90,
        "stream": True,
    }
    tasks = list(TEST)
    random.Random(args.seed).shuffle(tasks)
    plan = {
        "service": args.service,
        "seed": args.seed,
        "cap": args.cap,
        "source_digest": digest(env),
        "tasks": tasks,
        "request": request,
        "steps": STEPS,
        "arms": ARMS,
        "blocks": BLOCK_IDS,
    }
    args.output.mkdir()
    save(args.output / "plan.json", plan)
    with live(args) as take:
        here = json.loads((args.output / "environment.json").read_text())
        if (
            here["status"]
            or any(here[k] != env[k] for k in ("kernel", "version", "seconds", "warm"))
            or any(
                here["sha256"][k] != env["sha256"][k] for k in ("services.py", "load.c", args.binary.name)
            )
        ):
            raise ValueError("dirty workspace or incompatible source")
        for task in tasks:
            print("BEGIN", task, flush=True)
            episode(args.output, task, plan, sources, take, client)
            print("END", task, flush=True)


if __name__ == "__main__":
    main()
