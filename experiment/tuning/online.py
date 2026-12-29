"""One live four-step search, then independent deployments with different source evidence."""

import argparse
import json
import random
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from client import load_model
from interface.tuning import render_history, render_trials
from memory import MemoryReader
from retrieval.tuning import matched_sources, restrict_candidates

from .dataset import features, read_stage
from .measure import live
from .protocol import (
    BLOCKS,
    GRID,
    OBJECTIVE,
    PATTERNS,
    config_id,
    digest,
    rank,
    starting_configs,
    workloads,
)
from .search import ask, decode, describe, performance, values
from .services import SERVICES

# Predecessor, percent of capacity, arrival pattern. Held out from the offline study.
SWITCHES = {
    "R31": ("R5", 56, 0),
    "R32": ("R6", 56, 1),
    "R33": ("R4", 56, 2),
    "R34": ("R2", 74, 0),
    "R35": ("R3", 74, 1),
    "R36": ("R1", 74, 2),
}
TEST = tuple(SWITCHES)
ARMS = ("current", "near", "median", "repeat")
NO_HISTORY = ("", [])
STEPS = 4
BLOCK_IDS = (1, 2, 3, 4, 5)
INSTRUCTIONS = "Use only the supplied evidence. Return exactly one allowed label in the requested format."


def save(path, value):
    with path.open("x") as file:
        json.dump(value, file, sort_keys=True, allow_nan=False, indent=2)


def source_bank(folder, service, *, stage="sources"):
    """Open a single pinned past stage. Never consult other stores implicitly."""
    env = json.loads((folder / "environment.json").read_text())
    if env["stage"] != stage or env["service"] != service or env["status"]:
        raise ValueError("expected a clean source archive for this service")
    traffic = workloads(stage, env["cap"])
    tables, actual = read_stage(folder, [w for w, _, _ in traffic], stage, service, BLOCKS[stage])
    if actual != env["trials"]:
        raise ValueError("source archive changed")
    for name, rate, burst in traffic:
        if features(tables[name]) != {"service": service, "rate": rate, "burst": burst}:
            raise ValueError("wrong source traffic")
    return tables, env


def read(root, service, task):
    samples = MemoryReader(root).trials(experiment=service, workloads=[task], objective=OBJECTIVE)
    return sorted(samples, key=lambda s: s.trial.block)


def displayed_rank(metrics):
    latency, ontime, batch = map(float, performance(metrics))
    return rank({"p99_ms": latency, "ontime_pct": ontime, "batch_p05": batch})


def histories(sources, service, rate, burst, labels, candidates):
    """The two candidate histories differ only in whether per-block p99 is visible."""
    near = matched_sources(sources, service=service, rate=rate, burst=burst, rank=rank)["near"]
    (name,) = near
    restricted = restrict_candidates(sources[name], candidates, rank=displayed_rank)

    def render(selection, heading, repeat_value=None):
        text, evidence = render_history(
            selection,
            labels=labels,
            describe=lambda w: describe(sources[w]),
            values=values,
            repeat_value=repeat_value,
        )
        return heading + "\n" + text, evidence

    heading = "Prior workload, medians of 3 trials. * marks the best among these five settings."
    past = {
        "current": NO_HISTORY,
        "near": render(near, "Prior workload winner (*), medians of 3 trials:"),
        "median": render({name: restricted}, heading),
        "repeat": render(
            {name: restricted},
            heading + " Last three columns: individual p99_ms in block order.",
            lambda m: performance(m)[0],
        ),
    }
    return past, {"rule_near": near[name].winner, "rule_median": restricted.winner}


def question(service, rate, burst, labels, history, trials, final):
    text, trace = render_trials(trials, labels=labels, config_key=config_id, values=values)
    seen = {row["config"] for row in trace}
    allowed = {label: i for i, label in labels.items() if (i in seen) == final}
    menu = " ".join(f"{label}={'/'.join(map(str, GRID[i]))}" for i, label in labels.items())
    action = (
        "Each current reading is a single sample. Prior workloads may differ. "
        "Select ONE tested setting, including the initial option, for deployment. "
        "Aim for the best median performance across fresh runs."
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


def single_choice(allowed, reply, expected):
    label, error = decode({"menu": allowed, "start": None}, {}, reply, expected)
    return allowed.get(label), error


def decide(path, query, request, client, *, parse=single_choice):
    """On audit, consume the exact replies without a client. Fail closed on mismatched evidence."""
    prompt, allowed, evidence = query
    record = {"prompt": prompt, "evidence": evidence, "attempts": []}
    saved = json.loads(path.read_text()) if client is None else None
    waits = iter(request.get("transport_waits", [0]))
    invalid = 0
    while True:
        if client is not None:
            reply = ask(client, prompt, request)
        else:
            reply = saved["attempts"][len(record["attempts"])]["reply"]
        choice, error = parse(allowed, reply, request["expected_model"])
        record["attempts"].append({"reply": reply, "error": error})
        if error == "http_error" and reply.get("status") in {401, 402, 403, 404}:
            if client is not None:
                save(path, record)
            raise RuntimeError(f"model service unavailable (HTTP {reply['status']})")
        if not error or ("transport_waits" not in request and len(record["attempts"]) == 2):
            break
        # Retry outages without resampling valid choices or granting extra invalid choices.
        if error in {"http_error", "network_error", "timeout"}:
            wait = next(waits, None)
            if wait is None:
                break
            if client is not None and wait:
                time.sleep(wait)
        else:
            invalid += 1
            if invalid == 2:
                break
    if client is not None:
        save(path, record)
    elif record != saved:
        raise ValueError(f"decision replay disagrees at {path}")
    return choice


def retests(lock, seed):
    """Each block shares a new traffic seed. One configuration gets just one outcome per block."""
    pool = set(lock["deploy"].values())
    pool.update(lock["tried"])
    yield from retest_order(pool, seed)


def retest_order(pool, seed):
    for block in BLOCK_IDS:
        configs = sorted(pool)
        random.Random(seed + 100 + block).shuffle(configs)
        for i in configs:
            yield block, i, seed + 200 + block


def menu_labels(seed):
    order = list(range(len(GRID)))
    random.Random(seed).shuffle(order)
    return {i: f"A{j:02d}" for j, i in enumerate(order, 1)}


def episode(root, task, plan, sources, take, client):
    service, cap = plan["service"], plan["cap"]
    seed = plan["seed"] + 1000 * TEST.index(task)
    predecessor, pct, burst = SWITCHES[task]
    rate = cap * pct // 100
    labels = menu_labels(seed)
    start = starting_configs(sources, SWITCHES)[task]
    prior = features(sources[predecessor])
    case = root / task
    if client is not None:
        case.mkdir()

    shared = case / "search"
    take(0, task, rate, burst, start, seed, prior=(prior["rate"], prior["burst"]), root=shared)
    candidates = [start]
    for step in range(1, STEPS + 2):
        measured = [s for s in read(shared, service, task) if s.trial.block < step]
        if [s.trial.block for s in measured] != list(range(step)) or [
            config_id(s.trial.settings) for s in measured
        ] != candidates:
            raise ValueError("unexpected feedback history")
        if step > STEPS:
            break
        query = question(service, rate, burst, labels, NO_HISTORY, measured, False)
        choice = decide(case / f"search-{step}.json", query, plan["request"], client)
        if choice is None:
            raise RuntimeError("incomplete shared search")
        take(step, task, rate, burst, choice, seed + step, root=shared)
        candidates.append(choice)

    past, rules = histories(sources, service, rate, burst, labels, candidates)
    lowest = min(measured, key=lambda s: displayed_rank(s.trial.metrics))
    deploy = {"start": start, "rule_current": config_id(lowest.trial.settings), **rules}
    order = list(ARMS)
    random.Random(seed + 50).shuffle(order)
    failures = {}
    with ThreadPoolExecutor(max_workers=len(ARMS)) as pool:
        jobs = {}
        for arm in order:
            query = question(service, rate, burst, labels, past[arm], measured, True)
            jobs[arm] = pool.submit(decide, case / f"{arm}.json", query, plan["request"], client)
        for arm in ARMS:
            choice = jobs[arm].result()
            if choice is None:
                failures[arm] = STEPS + 1
                choice = start
            deploy[arm] = choice
    if len(failures) == len(ARMS):
        raise RuntimeError("no valid deployment decisions")
    lock = {"deploy": deploy, "tried": candidates[1:], "failures": failures}
    path = case / "deployment.json"
    if client is not None:
        save(path, lock)
    elif json.loads(path.read_text()) != lock:
        raise ValueError("deployment changed")
    for block, i, trial_seed in retests(lock, seed):
        take(block, task, rate, burst, i, trial_seed, root=case / "blind")
    return lock


def model_request(client):
    return {
        "expected_model": client.model,
        "protocol": client.protocol,
        "endpoint": client.endpoint_sha256,
        "instructions": INSTRUCTIONS,
        "effort": client.reasoning_effort,
        "timeout": 90,
        "stream": True,
    }


def requests(profiles):
    settings = {(m.protocol, m.endpoint_sha256, m.reasoning_effort) for m in profiles.values()}
    if (
        len(settings) != 1
        or any(m.protocol != "chat_completions" for m in profiles.values())
        or len({m.model for m in profiles.values()}) != len(profiles)
    ):
        raise ValueError("use distinct models on a common protocol (Chat Completions), endpoint and effort")
    return {name: model_request(client) for name, client in profiles.items()}


def check_live(args, env):
    here = json.loads((args.output / "environment.json").read_text())
    if (
        here["status"]
        or any(here[k] != env[k] for k in ("kernel", "version", "seconds", "warm"))
        or any(
            here["sha256"][k] != env["sha256"][k] for k in ("services.py", "load.c", args.binary.name)
        )
    ):
        raise ValueError("dirty workspace or incompatible source")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--sources", type=Path, required=True)
    p.add_argument("--service", choices=SERVICES, required=True)
    p.add_argument("--binary", type=Path, required=True)
    p.add_argument("--load", type=Path, required=True)
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--expected-model", required=True)
    p.add_argument("--profile", help="Model profile (default: local selection)")
    args = p.parse_args()
    args.binary, args.load = args.binary.absolute(), args.load.resolve(strict=True)
    args.output = args.output.resolve()
    sources, env = source_bank(args.sources, args.service)
    args.mode, args.cap, args.seconds, args.warm = "online", env["cap"], 4, 1
    client = load_model(args.profile)
    if client.model != args.expected_model or not 0 < args.seed < 2**32 - 10000:
        p.error("unexpected model or seed")
    request = model_request(client)
    tasks = list(TEST)
    random.Random(args.seed).shuffle(tasks)
    plan = {
        "service": args.service,
        "seed": args.seed,
        "cap": args.cap,
        "source_digest": digest(env),
        "tasks": tasks,
        "switches": SWITCHES,
        "request": request,
        "steps": STEPS,
        "arms": ARMS,
        "blocks": BLOCK_IDS,
    }
    args.output.mkdir()
    save(args.output / "plan.json", plan)
    with live(args) as take:
        check_live(args, env)
        for task in tasks:
            print("BEGIN", task, flush=True)
            episode(args.output, task, plan, sources, take, client)
            print("END", task, flush=True)


if __name__ == "__main__":
    main()
