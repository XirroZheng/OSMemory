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
from statistics import mean

from client import ChatCompletions
from client.chat import ModelError
from interface.tuning import render_history
from memory import MemoryReader
from retrieval.tuning import aggregate, select

from .measure import GRID, METRICS, OBJECTIVE, REF, config_id

TRAIN = ("R1", "R2", "R3", "R4")
TEST = ("R5", "R6")
BASE = ("none", "winner", "top2", "cross", "cross_masked", "full")
LIMIT = {"winner": 1, "top2": 2, "top3": 3, "cross": 2, "common": 2}


def rank(metrics):
    ok, bg = metrics["ontime_pct"], metrics["batch_p05"]
    deficit = max(99 - ok, 0) / 99 + max(3500 - bg, 0) / 3500
    return deficit, metrics["p99_ms"]


def load_tables(data, stage, workloads, *, profile=False):
    reader = MemoryReader(data / stage / "memory")
    samples = reader.trials(experiment="redis", workloads=workloads, objective=OBJECTIVE)
    tables = aggregate(samples, config_key=config_id, blocks=[0] if profile else [1, 2, 3])
    expected = {REF} if profile else set(range(len(GRID)))
    for w in workloads:
        if set(tables.get(w, {})) != expected:
            raise ValueError(f"incomplete {stage} trial grid for {w}")
        if any(
            t.metrics.keys() != set(METRICS) or t.metrics["p99_ms"] <= 0 for t in tables[w].values()
        ):
            raise ValueError("invalid Redis trial metrics")
    return tables


def features(table):
    return next(iter(table.values())).samples[0].trial.features


def neighbors(profile, sources):
    q = features(profile)

    def distance(w):
        f = features(sources[w])
        return (f["burst"] != q["burst"], abs(f["rate"] - q["rate"]), f["rate"], w)

    return sorted(sources, key=distance)


def history(data, task):
    stage = "profile" if task in TRAIN else "midprofile"
    profile = load_tables(data, stage, [task], profile=True)[task]
    sources = load_tables(data, "matrix", [w for w in TRAIN if w != task])
    return profile, sources


def best(table):
    return min(table, key=lambda i: (rank(table[i].metrics), i))


def describe(table):
    f = features(table)
    return str(f["rate"]) + (" burst" if f["burst"] else " steady")


def values(metrics, kernel):
    p, ok, bg, th, psi = (metrics[k] for k in METRICS)
    return f"{p:.2f} {ok:.3f} {bg:.0f}" + (f" {th:.1f} {psi:.1f}" if kernel else "")


def prompt(task, profile, sources, mode, seed):
    selection = mode.removesuffix("_masked")
    selected = (
        select(
            sources,
            target=task,
            sources=neighbors(profile, sources),
            rank=rank,
            limit=LIMIT.get(selection, len(GRID)),
            strategy=selection if selection in ("cross", "common") else "local",
        )
        if mode != "none"
        else {}
    )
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
        f"Target {describe(profile)} GET/s, independent initial measurement: {names[REF]} {values(profile[REF].metrics, True)}",
        "History rows are medians of three runs. * marks each source's top setting by the stated objective. ? means hidden.",
    ]
    keys = sorted(selected)
    rng.shuffle(keys)
    body, trace = render_history(
        {w: selected[w] for w in keys},
        labels=names,
        describe=lambda w: describe(sources[w]) + " GET/s",
        values=lambda metrics: values(metrics, mode == "kernel"),
        mask="? ? ?" if mode == "masked" or mode.endswith("_masked") else None,
    )
    lines.append(body)
    return "\n".join(lines), {v: k for k, v in names.items()}, trace


def read(path):
    with path.open() as f:
        return list(map(json.loads, f))


def plans(data, tasks, modes, seeds):
    planned = []
    for task in tasks:
        profile, sources = history(data, task)
        for seed in seeds:
            for mode in modes:
                msg, mapping, trace = prompt(task, profile, sources, mode, seed)
                planned.append(
                    {
                        "task": task,
                        "mode": mode,
                        "seed": seed,
                        "prompt": msg,
                        "mapping": mapping,
                        "profile_trial": profile[REF].samples[0].trial.trial_id,
                        "evidence": trace,
                        "sha": hashlib.sha256(msg.encode()).hexdigest(),
                    }
                )
    random.Random(1906).shuffle(planned)
    return planned


def job(p):
    return p["task"], p["mode"], p["seed"]


def checked(log, planned):
    results = {}
    for entry in log:
        key = job(entry)
        if (
            key in results
            or key not in planned
            or any(entry.get(k) != v for k, v in planned[key].items())
        ):
            raise ValueError("duplicate or changed decision, use a fresh round")
        results[key] = entry
    return results


def check_model(entries, expected=None):
    """Keep one request profile and one reported model across successful replies."""
    reported = set()
    for entry in entries:
        profile = entry.get("requested_model"), entry.get("reasoning_effort"), entry.get("stream")
        if not profile[0] or "reasoning_effort" not in entry or type(profile[2]) is not bool:
            raise ValueError("missing model, reasoning effort or transport")
        if expected is None:
            expected = profile
        if profile != expected:
            raise ValueError("model, reasoning effort or transport changed, use a fresh round")
        if "error" not in entry:
            if not entry.get("model"):
                raise ValueError("missing reported model")
            reported.add(entry["model"])
    if len(reported) > 1:
        raise ValueError("mixed reported models, use a fresh round")


def infer(client, p, timeout, *, stream):
    start = time.monotonic()
    p = dict(
        p,
        started=datetime.now(UTC).isoformat(),
        requested_model=client.model,
        stream=stream,
        reasoning_effort=client.reasoning_effort,
        model=client.model,
        config=None,
    )
    try:
        reply = client.complete(
            [{"role": "user", "content": p["prompt"]}], [], timeout=timeout, stream=stream
        )
        choice = reply["choices"][0]
        raw = choice["message"]["content"] or ""
        p.update(
            model=reply["model"],
            raw=raw,
            usage=reply.get("usage") or {},
            finish=choice["finish_reason"],
        )
        if re.fullmatch("[A-L]", raw.strip()) and choice["finish_reason"] == "stop":
            p["config"] = p["mapping"][raw.strip()]
    except ModelError as exc:
        p.update(error=str(exc), status=exc.status)
    p["seconds"] = round(time.monotonic() - start, 3)
    return p


def evaluate(tables, plans):
    out = []
    for p in plans:
        task = p["task"]
        t = tables[task]
        fallback = p["config"] is None
        i = REF if fallback else p["config"]
        y = t[i].metrics
        feasible = rank(y)[0] == 0
        oracle = best(t)
        optimum = t[oracle].metrics
        if rank(optimum)[0] != 0:
            oracle = None
        opt_ms = optimum["p99_ms"] if oracle is not None else None
        out.append(
            {
                "task": task,
                "mode": p["mode"],
                "seed": p["seed"],
                "config": i,
                "fallback": int(fallback),
                "p99": y["p99_ms"],
                "feasible": int(feasible),
                "oracle": oracle,
                "opt_ms": opt_ms,
                "regret": round(100 * (y["p99_ms"] / opt_ms - 1), 3) if feasible else None,
                "tokens": p.get("usage", {}).get("prompt_tokens"),
                "seconds": p.get("seconds"),
            }
        )
    return out


def baselines(data, tasks):
    for task in tasks:
        profile, hist = history(data, task)
        near = neighbors(profile, hist)[0]
        ranks = [sorted(t, key=lambda i: (rank(t[i].metrics), i)) for t in hist.values()]
        common = min(range(len(GRID)), key=lambda i: mean(order.index(i) for order in ranks))
        for mode, i in (("reference", REF), ("nearest", best(hist[near])), ("mean_rank", common)):
            yield {"task": task, "mode": mode, "seed": 0, "config": i}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("inspect", "infer", "retry", "score"))
    parser.add_argument("data", type=Path)
    parser.add_argument("--tasks", nargs="+", choices=TRAIN + TEST, default=TRAIN)
    parser.add_argument(
        "--modes",
        nargs="+",
        choices=(*BASE, "top3", "masked", "kernel", "common", "common_masked"),
        default=BASE,
    )
    parser.add_argument("--seeds", type=int, nargs="+", default=[11, 23, 37])
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--round", default="v21")
    parser.add_argument("--workers", type=int, default=2)
    a = parser.parse_args()
    if any(len(set(group)) != len(group) for group in (a.tasks, a.modes, a.seeds)):
        parser.error("tasks, modes and seeds must not repeat")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", a.round):
        parser.error("invalid round name")
    pending = plans(a.data, a.tasks, a.modes, a.seeds)
    if a.action == "inspect":
        for p in pending:
            print(p["task"], p["mode"], p["seed"], len(p["evidence"]), p["sha"][:12])
        print(pending[0]["prompt"])
        return

    outfile = a.data / (a.round + ".jsonl")
    retries = outfile.with_suffix(".retry.jsonl")
    planned = {job(p): p for p in pending}
    choices = checked(read(outfile) if outfile.exists() else [], planned)
    timeouts = {k: planned[k] for k, p in choices.items() if p.get("error") == "timeout"}
    attempts = checked(read(retries) if retries.exists() else [], timeouts)
    entries = (*choices.values(), *attempts.values())
    if a.action in ("infer", "retry"):
        client = ChatCompletions.from_profile()
        check_model(entries, (client.model, client.reasoning_effort, a.stream))
        target, todo, done = (
            (outfile, planned, choices) if a.action == "infer" else (retries, timeouts, attempts)
        )
        with target.open("a") as f, ThreadPoolExecutor(a.workers) as pool:
            for p in pool.map(
                lambda p: infer(client, p, a.timeout, stream=a.stream),
                [p for k, p in todo.items() if k not in done],
            ):
                print(json.dumps(p), file=f, flush=True)
                print(
                    p["task"], p["mode"], p["config"], p.get("error", ""), p["seconds"], flush=True
                )
        return

    check_model(entries)
    if choices.keys() != planned.keys():
        raise ValueError("decision log is incomplete")
    tables = {}
    for stage, group in (("matrix", TRAIN), ("midpoint", TEST)):
        if targets := [w for w in a.tasks if w in group]:
            grid = load_tables(a.data, stage, targets)
            profile_stage = "profile" if stage == "matrix" else "midprofile"
            profiles = load_tables(a.data, profile_stage, targets, profile=True)
            for w in targets:
                if features(profiles[w]) != features(grid[w]):
                    raise ValueError(f"{w} profile and scoring workloads disagree")
            tables.update(grid)
    baseline = list(baselines(a.data, a.tasks))
    resolved = choices.copy()
    for k, retry in attempts.items():
        resolved[k] = dict(retry, seconds=round(choices[k]["seconds"] + retry["seconds"], 3))
    for path, group in [(outfile.with_suffix(".first.jsonl"), choices), (outfile, resolved)]:
        save_scores(path, evaluate(tables, list(group.values()) + baseline))


def paired_results(scores):
    """Compare the same workload and permutation. Only feasible pairs have a latency comparison."""
    index = {job(p): p for p in scores}
    for method, control in (
        ("cross", "top2"),
        ("cross", "cross_masked"),
        ("common", "common_masked"),
    ):
        for task in sorted({p["task"] for p in scores}):
            pairs = [
                (p, index[task, control, seed])
                for (w, mode, seed), p in index.items()
                if w == task and mode == method and (task, control, seed) in index
            ]
            if not pairs:
                continue
            delta = [p["p99"] - q["p99"] for p, q in pairs if p["feasible"] and q["feasible"]]
            yield {
                "task": task,
                "control": control,
                "pairs": len(pairs),
                f"{method}_feasible": sum(p["feasible"] for p, _ in pairs),
                "control_feasible": sum(q["feasible"] for _, q in pairs),
                "wins": sum(d < 0 for d in delta),
                "ties": delta.count(0),
                "losses": sum(d > 0 for d in delta),
                "with_fallback": sum(bool(p["fallback"] or q["fallback"]) for p, q in pairs),
            }


def save_scores(outfile, scores):
    with outfile.with_suffix(".csv").open("w") as f:
        writer = csv.DictWriter(f, fieldnames=list(scores[0]))
        writer.writeheader()
        writer.writerows(scores)
    print(outfile.with_suffix(".csv").name)
    for mode in dict.fromkeys(p["mode"] for p in scores):
        group = sorted(
            (p for p in scores if p["mode"] == mode), key=lambda p: (p["task"], p["seed"])
        )
        reg = [p["regret"] for p in group if p["feasible"]]
        tokens = [p["tokens"] for p in group if p["tokens"] is not None]
        print(
            mode,
            f"{len(reg)}/{len(group)} feasible",
            round(mean(reg), 2) if reg else "-",
            [p["config"] for p in group],
            round(mean(tokens), 2) if tokens else "-",
        )
    for comparison in paired_results(scores):
        print(comparison)


if __name__ == "__main__":
    main()
