"""One-shot selection from historical evidence. Scoring never calls a model."""

import argparse
import csv
import hashlib
import json
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean, median

from client import ChatCompletions
from client.chat import ModelError

from .measure import GRID, REF

TRAIN = ("R1", "R2", "R3", "R4")
BASE = ("none", "winner", "masked", "full", "kernel")


# Mean excess p99 is only computed for feasible choices.
def metrics(r):
    cpu = r["redis"]
    a, b = map(datetime.fromisoformat, r["endpoints"])
    return (
        r["p99"],
        100 * (1 - r["late"] / r["n"]),
        sorted(r["progress"])[(len(r["progress"]) - 1) // 20],
        100 * cpu["nr_throttled"] / max(cpu["nr_periods"], 1),
        cpu["psi_usec"] / 10000 / (b - a).total_seconds(),
    )


def rank(y):
    p, ok, bg, *_ = y
    deficit = max(99 - ok, 0) / 99 + max(3500 - bg, 0) / 3500
    return deficit, p


def table(rows, task):
    groups = [
        [r for r in rows if r["workload"] == task and r["config"] == i] for i in range(len(GRID))
    ]
    for group in groups:
        if sorted(r["block"] for r in group) != [1, 2, 3]:
            raise ValueError("expected three blocks for " + task)
    return [tuple(map(median, zip(*map(metrics, g)))) for g in groups]


def history(rows, task):
    return {w: table(rows, w) for w in TRAIN if w != task}


def best(t):
    return min(range(len(t)), key=lambda i: rank(t[i]))


def describe(r):
    return str(r["rate"]) + (" burst" if r["burst"] else " steady")


def values(y, kernel):
    p, ok, bg, th, psi = y
    return f"{p:.2f} {ok:.3f} {bg:.0f}" + (f" {th:.1f} {psi:.1f}" if kernel else "")


def prompt(profile, profiles, sources, mode, seed):
    task = profile["workload"]
    assert task not in sources
    rng = random.Random(f"{task}-{seed}")
    order = list(range(len(GRID)))
    rng.shuffle(order)
    names = {i: chr(65 + j) for j, i in enumerate(order)}
    menu = " ".join(f"{names[i]}={GRID[i][0]}/{GRID[i][1]}" for i in order)
    lines = [
        "Choose one Linux CPU setting for a new Redis GET workload. Return only the single menu letter.",
        (
            "Redis and a busy batch job share one logical CPU in sibling cgroups. Batch weight 100, no cap. "
            "Redis quota is 60% of each period. Steady is uniform; burst is 3x for 40ms then 0.5x for 160ms per 200ms."
        ),
        (
            "Minimize planned-arrival p99 (ms) subject to ontime >=99% (100ms deadline) and batch >=3500 "
            "(5th percentile work units per 100ms). If impossible minimize summed relative shortfalls."
        ),
        "Menu letter=period_ms/weight: " + menu,
        "Columns: letter p99 ontime% batch [throttled_periods% CPU_pressure%].",
        f"Target {describe(profile)} GET/s, independent initial measurement: {names[REF]} {values(metrics(profile), True)}",
        "History rows are medians of three runs. * marks each source's best feasible setting. ? means hidden.",
    ]
    keys = list(sources)
    rng.shuffle(keys)
    if mode == "none":
        lines.append("No history.")
    else:
        for w in keys:
            t = sources[w]
            top = best(t)
            lines.append(f"Source {describe(profiles[w])} GET/s")
            for i in order:
                if mode == "top3" and i not in sorted(order, key=lambda j: rank(t[j]))[:3]:
                    continue
                if mode == "winner" and i != top:
                    continue
                content = (
                    "? ? ?" if mode == "masked" and i != top else values(t[i], mode == "kernel")
                )
                lines.append(("*" if i == top else "") + names[i] + " " + content)
    return "\n".join(lines), {v: k for k, v in names.items()}


def read(path):
    with path.open() as f:
        return list(map(json.loads, f))


def plans(profiles, rows, tasks, modes, seeds):
    planned = []
    for task in tasks:
        source_rows = [r for r in rows if r["workload"] != task]
        for seed in seeds:
            for mode in modes:
                msg, mapping = prompt(
                    profiles[task], profiles, history(source_rows, task), mode, seed
                )
                planned.append(
                    {
                        "task": task,
                        "mode": mode,
                        "seed": seed,
                        "prompt": msg,
                        "mapping": mapping,
                        "sha": hashlib.sha256(msg.encode()).hexdigest(),
                    }
                )
    random.Random(1906).shuffle(planned)
    return planned


def infer(p, timeout):
    client = ChatCompletions.from_profile()
    start = time.monotonic()
    p = dict(p, started=datetime.now(UTC).isoformat(), model=client.model, config=None)
    try:
        reply = client.complete([{"role": "user", "content": p["prompt"]}], [], timeout=timeout)
        choice = reply["choices"][0]
        raw = choice["message"]["content"] or ""
        p.update(
            model=reply["model"], raw=raw, usage=reply["usage"], finish=choice["finish_reason"]
        )
        if re.fullmatch("[A-L]", raw.strip()) and choice["finish_reason"] == "stop":
            p["config"] = p["mapping"][raw.strip()]
    except ModelError as exc:
        p.update(error=str(exc), status=exc.status)
    p["seconds"] = round(time.monotonic() - start, 3)
    return p


def evaluate(rows, plans):
    out = []
    for p in plans:
        task = p["task"]
        t = table(rows, task)
        fallback = p["config"] is None
        i = REF if fallback else p["config"]
        y = t[i]
        feasible = bool(y and rank(y)[0] == 0)
        oracle = best(t)
        out.append(
            {
                "task": task,
                "mode": p["mode"],
                "seed": p["seed"],
                "config": i,
                "fallback": int(fallback),
                "p99": y[0],
                "feasible": int(feasible),
                "oracle": oracle,
                "opt_ms": t[oracle][0],
                "regret": round(100 * (y[0] / t[oracle][0] - 1), 3) if feasible else None,
                "tokens": p.get("usage", {}).get("prompt_tokens"),
                "seconds": p.get("seconds"),
            }
        )
    return out


def baselines(rows, profiles, tasks):
    for task in tasks:
        hist = history(rows, task)
        q = profiles[task]
        near = min(
            hist,
            key=lambda w: (
                profiles[w]["burst"] != q["burst"],
                abs(profiles[w]["rate"] - q["rate"]),
            ),
        )
        ranks = [sorted(range(len(GRID)), key=lambda i: rank(t[i])) for t in hist.values()]
        common = min(range(len(GRID)), key=lambda i: mean(order.index(i) for order in ranks))
        for mode, i in (("reference", REF), ("nearest", best(hist[near])), ("mean_rank", common)):
            yield {"task": task, "mode": mode, "seed": 0, "config": i}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("inspect", "infer", "retry", "score"))
    parser.add_argument("data", type=Path)
    parser.add_argument("--tasks", nargs="+", default=TRAIN)
    parser.add_argument("--modes", nargs="+", choices=(*BASE, "top3"), default=BASE)
    parser.add_argument("--seeds", type=int, nargs="+", default=[11, 23, 37])
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--round", default="r1")
    parser.add_argument("--workers", type=int, default=2)
    a = parser.parse_args()
    profiles = {r["workload"]: r for r in read(a.data / "profile/rows.jsonl")}
    rows = read(a.data / "matrix/rows.jsonl")
    if set(a.tasks) & {"R5", "R6"}:
        for r in read(a.data / "midprofile/rows.jsonl"):
            if r["rate"] == 156000:
                task = "R6" if r["burst"] else "R5"
                profiles[task] = dict(r, workload=task)
        if a.action == "score":
            rows += read(a.data / "midpoint/rows.jsonl")
    outfile = a.data / (a.round + ".jsonl")
    choices = read(outfile) if outfile.exists() else []
    pending = plans(profiles, rows, a.tasks, a.modes, a.seeds)
    if a.action == "inspect":
        print(len(pending), pending[0]["prompt"])
    retries = outfile.with_suffix(".retry.jsonl")
    attempts = read(retries) if retries.exists() else []
    if a.action in ("infer", "retry"):
        target = outfile
        if a.action == "retry":
            target = retries
            timeouts = {p["sha"] for p in choices if p.get("error") == "timeout"}
            pending = [p for p in pending if p["sha"] in timeouts]
            choices = attempts
        done = {p["sha"] for p in choices}
        with target.open("a") as f, ThreadPoolExecutor(a.workers) as pool:
            for p in pool.map(
                lambda p: infer(p, a.timeout), [p for p in pending if p["sha"] not in done]
            ):
                print(json.dumps(p), file=f, flush=True)
                print(
                    p["task"], p["mode"], p["config"], p.get("error", ""), p["seconds"], flush=True
                )
    if a.action == "score":
        if {p["sha"] for p in choices} != {p["sha"] for p in pending}:
            raise ValueError("choice set does not match the planned prompts")
        resolved = {r["sha"]: r for r in attempts}
        first = choices
        primary = []
        for p in choices:
            retry = resolved.get(p["sha"])
            if retry:
                if p.get("error") != "timeout":
                    raise ValueError("retry without timeout")
                p = dict(retry, seconds=round(p["seconds"] + retry["seconds"], 3))
            primary.append(p)
        for label, group in [("first", first), ("resolved", primary)]:
            scores = evaluate(rows, group + list(baselines(rows, profiles, a.tasks)))
            save_scores(
                outfile if label == "resolved" else outfile.with_suffix(".first.jsonl"), scores
            )


def save_scores(outfile, scores):
    with outfile.with_suffix(".csv").open("w") as f:
        writer = csv.DictWriter(f, fieldnames=list(scores[0]))
        writer.writeheader()
        writer.writerows(scores)
    for mode in dict.fromkeys(p["mode"] for p in scores):
        group = sorted(
            (p for p in scores if p["mode"] == mode), key=lambda p: (p["task"], p["seed"])
        )
        reg = [p["regret"] for p in group if p["feasible"]]
        print(
            mode,
            len(reg),
            round(mean(reg), 2) if reg else "-",
            [p["config"] for p in group],
            round(mean([p["tokens"] for p in group if p["tokens"]] or [0]), 2),
        )


if __name__ == "__main__":
    main()
