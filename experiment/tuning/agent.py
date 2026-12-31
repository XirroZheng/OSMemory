"""Independent agent questions on A/B. Only the offline scoring pass can open C."""

import argparse
import json
import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import mean

from client import Budget, ask, load_model

from . import agent_tuning, restore
from .dataset import check_records, features
from .online import save, source_bank
from .paired import effect
from .protocol import TEST, digest
from .reuse import BLOCK_IDS, hit, load_grids
from .scoring import threshold, write_csv
from .services import SERVICES

ARMS = ("current", "raw", "table", "memory", "given")
BUDGET = Budget(max_rounds=5, max_calls=6, max_tool_bytes=32768, timeout_seconds=300)


class Trace:
    """Capture authorized inputs and replies, never the provider's private continuation."""

    def __init__(self, tools):
        self.bound = tools.for_question()
        self.calls = []
        self.snapshot_ids = self.bound.snapshot_ids

    def definitions(self):
        return self.bound.definitions()

    def for_question(self):
        return self

    def invoke(self, name, arguments):
        reply = self.bound.invoke(name, arguments)
        self.calls.append(dict(name=name, arguments=arguments, reply=reply))
        return reply


def session(path, question, arm, model):
    prompt, tools, grade = question(arm)
    spec = digest([prompt, tools.definitions() if tools else []])
    if path.exists():
        record = json.loads(path.read_text())
    else:
        if model is None:
            raise ValueError("missing session")
        attempts = []
        for _ in range(2):
            trace = Trace(tools) if tools else None
            result = ask(model, prompt, tools=trace, expected_model=model.model, budget=BUDGET)
            attempts.append(dict(result=result, calls=trace.calls if trace else []))
            if result["tool_calls"] or (result["stop_reason"] not in ("timeout", "network_error")
                                        and result["http_status"] not in (429, 500, 502, 503, 504)):
                break
        record = dict(spec=spec, attempts=attempts)
        save(path, record)
    if record["spec"] != spec:
        raise ValueError("question or tool permissions changed")
    attempts = record["attempts"]
    results = [attempt["result"] for attempt in attempts]
    last = results[-1]
    if last["http_status"] in (401, 402, 403, 404) or last["stop_reason"] == "unverified_model":
        raise RuntimeError(f"model unavailable: {last['stop_reason']} {last['http_status']}")
    if model is None:
        for attempt in attempts:
            bound = tools.for_question() if tools else None
            for call in attempt["calls"]:
                if bound is None or digest(bound.invoke(call["name"], call["arguments"])) != digest(call["reply"]):
                    raise ValueError("tool evidence changed")
    calls = attempts[-1]["calls"]
    # A batch interrupted by a budget limit never reaches another model turn.
    replies = [c["reply"] for c, step in zip(calls, last["tool_calls"], strict=True)
               if step["round"] < last["rounds"]]
    ok = last["stop_reason"] == "stop"
    grades = grade(last["answer"] if ok else "", replies)
    if "tests" in grades:
        grades["tests"] = 1 + sum(c["name"] == "measure" and c["reply"]["status"] == "ok" for c in calls)
    tokens = [r["usage"]["total_tokens"] for r in results]
    return dict(stop=last["stop_reason"], answered=int(ok), attempts=len(results),
                calls=sum(len(r["tool_calls"]) for r in results), rounds=sum(r["rounds"] for r in results),
                tokens=sum(tokens) if None not in tokens else None, elapsed_ms=sum(r["elapsed_ms"] for r in results),
                tool_bytes=sum(r["tool_bytes"] for r in results), **grades)


def run(out, jobs, inputs, model=None, *, pilot=False):
    plan = out / "plan.json"
    inputs = digest([inputs, sorted(jobs)])
    if model:
        out.mkdir(exist_ok=True)
        manifest = dict(model=model.model, effort=model.reasoning_effort, protocol=model.protocol,
                        endpoint=model.endpoint_sha256, inputs=inputs, budget=vars(BUDGET))
        if not plan.exists():
            save(plan, manifest)
        if json.loads(plan.read_text()) != manifest:
            raise ValueError("model or inputs changed")
    elif json.loads(plan.read_text())["inputs"] != inputs:
        raise ValueError("inputs changed")

    def work(key):
        task, service, w, block, arm = key
        path = out / ("-".join(map(str, key)) + ".json")
        metrics = session(path, jobs[key[:-1]], arm, model)
        return dict(task=task, service=service, workload=w, block=block, arm=arm, **metrics)

    keys = [(*key, arm) for key in sorted(jobs) for arm in ARMS]
    if pilot:
        keys = [k for k in keys if k[1:3] == (SERVICES[0], TEST[0]) and k[3] in (0, BLOCK_IDS[0])]
        if len(keys) != 2 * len(ARMS):
            raise ValueError("pilot requires one restore and one tuning case in all arms")
    random.Random(93130).shuffle(keys)
    rows = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for i in range(0, len(keys), 4):
            rows.extend(pool.map(work, keys[i:i + 4]))
            if model and len(rows) >= 20 and not any(r["answered"] for r in rows[-20:]):
                raise RuntimeError("20 consecutive unavailable sessions")
            if model and (len(rows) % 20 == 0 or len(rows) == len(keys)):
                print(len(rows), "/", len(keys), flush=True)
    lock = out / ("pilot.json" if pilot else "locked.json")
    if model and not lock.exists():
        save(lock, rows)
    if json.loads(lock.read_text()) != rows:
        raise ValueError("agent lock changed")
    return rows


def score(row, grid):
    limit = threshold(grid, 0.05)
    good = {i for i, e in grid.items() if hit(e.metrics, limit)}
    success = int(row["config"] in good)
    winners = row.pop("winners")
    row.update(success=success, grounded=success * row["supported"], valid=int(row["config"] is not None),
               first_hit=int(row["first"] in good), saw_good_winner=int(bool(good.intersection(winners))))


def summary(rows):
    groups = {arm: {(r["service"], r["workload"], r["block"]): r for r in rows if r["arm"] == arm}
              for arm in ARMS}
    keys = groups["memory"].keys()
    if not keys or any(g.keys() != keys for g in groups.values()) or len(rows) != len(keys) * len(ARMS):
        raise ValueError("unpaired sessions")
    counts = {}
    for arm, group in groups.items():
        items = list(group.values())
        counts[arm] = {k: sum(r[k] for r in items) for k in (
            "answered", "success", "grounded", "supported", "cited", "changed", "abstained", "valid",
            "retrieved", "saw_good_winner", "first_hit", "tests", "calls", "attempts", "rounds"
        ) if k in items[0]}
        counts[arm].update(unsupported_citations=sum(r["cited"] - r["supported"] for r in items),
                           tokens_reported=sum(r["tokens"] or 0 for r in items),
                           tokens_unknown=sum(r["tokens"] is None for r in items),
                           mean_ms=mean(r["elapsed_ms"] for r in items))
    contrasts = {}
    for arm, group in groups.items():
        if arm == "memory":
            continue
        deltas = {k: groups["memory"][k]["success"] - group[k]["success"] for k in keys}
        contrasts[arm] = dict(wins=sum(v > 0 for v in deltas.values()), losses=sum(v < 0 for v in deltas.values()),
                              delta_and_interval_pp=effect(deltas))
    return dict(n=len(keys), counts=counts, memory_minus=contrasts)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("output", type=Path)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--heldout", type=Path, help="verify all sessions and score against C offline")
    mode.add_argument("--pilot", action="store_true", help="run and verify one case of each kind without C")
    p.add_argument("--blocks", type=int, choices=range(1, len(BLOCK_IDS) + 1), default=len(BLOCK_IDS),
                   help="use the first N feedback blocks per target")
    args = p.parse_args(argv)
    cases, inputs, seen = load_grids(args.archive)
    jobs = {}
    for service in SERVICES:
        folder = args.archive / service / "matrix"
        # load_grids stores one workload per case. Retrieval needs the entire service bank.
        tables = {w: cases[service, w, BLOCK_IDS[0]][0] for w in TEST}
        for w in TEST:
            for b in BLOCK_IDS[:args.blocks]:
                feedback = cases[service, w, b][1]
                jobs["tune", service, w, b] = agent_tuning.build(tables, feedback, b)
        for name, question in restore.build(folder, service, tables).items():
            jobs["restore", service, name, 0] = question
    rows = run(args.output, jobs, inputs, None if args.heldout else load_model(), pilot=args.pilot)
    if args.pilot:
        run(args.output, jobs, inputs, pilot=True)
    if not args.heldout:
        return
    report = {}
    grids = {}
    for service in SERVICES:
        table, env = source_bank(args.heldout / service / "validation", service, stage="validation")
        check_records(table, service, "C", None, seen)
        if env["seed"] in {e["seed"] for e in inputs[service]} or any(
            features(table[w]) != features(cases[service, w, BLOCK_IDS[0]][0]) for w in TEST
        ):
            raise ValueError("invalid heldout grid")
        grids[service] = table
        report[service] = digest(env)
    for task in ("restore", "tune"):
        subset = [r for r in rows if r["task"] == task]
        if task == "tune":
            for row in subset:
                score(row, grids[row["service"]][row["workload"]])
        write_csv(None, args.output / (task + ".csv"), subset)
        report[task] = summary(subset)
    save(args.output / "summary.json", report)


if __name__ == "__main__":
    main()
