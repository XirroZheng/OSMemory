"""Blinded first-choice experiment. Only infer needs a model profile."""

import argparse
import hashlib
import json
import random
import re
import time
from datetime import UTC, datetime
from pathlib import Path

from client import ChatCompletions
from client.chat import ModelError
from interface.tuning import render_history
from memory import MemoryReader
from retrieval.tuning import aggregate, select

from .measure import (
    BLOCKS,
    GRID,
    METRICS,
    OBJECTIVE,
    REF,
    TEST,
    TRAIN,
    config_id,
    trial_digest,
)
from .scoring import answer, baselines, evaluate, rank, save_scores

BASE = ("none", "winner", "top2", "common", "common_masked")
MODES = BASE + ("full", "cross", "cross_masked")


def dataset_id(data):
    """Bind both stages, including the sealed target grid, without using target scores."""
    stages = {}
    for stage in ("profile", "matrix"):
        env = json.loads((data / stage / "environment.json").read_text())
        if env["stage"] != stage or set(env["trials"]) != set(TRAIN + TEST):
            raise ValueError(f"incomplete or mismatched {stage} manifest")
        stages[stage] = env
    profile, matrix = stages["profile"], stages["matrix"]
    for key in ("cap", "seconds", "warm", "boot", "kernel", "python", "git", "status", "sha256"):
        if profile[key] != matrix[key]:
            raise ValueError(f"profile and matrix disagree on {key}")
    if profile["seed"] == matrix["seed"]:
        raise ValueError("use independent profile and matrix seeds")
    return hashlib.sha256(json.dumps(stages, sort_keys=True).encode()).hexdigest()


def load_tables(data, stage, workloads):
    root = data / stage
    manifest = json.loads((root / "environment.json").read_text())
    reader = MemoryReader(root / "memory")
    samples = reader.trials(experiment="redis", workloads=workloads, objective=OBJECTIVE)
    profile = stage == "profile"
    tables = aggregate(samples, config_key=config_id, blocks=[0] if profile else BLOCKS)
    expected = {REF} if profile else set(range(len(GRID)))
    for w in workloads:
        if set(tables.get(w, {})) != expected:
            raise ValueError(f"incomplete {stage} trial grid for {w}")
        entries = tables[w].values()
        if any(t.metrics.keys() != set(METRICS) or t.metrics["p99_ms"] <= 0 for t in entries):
            raise ValueError("invalid Redis trial metrics")
        digest = trial_digest(s for t in entries for s in t.samples)
        if digest != manifest["trials"][w]:
            raise ValueError(f"{stage} results changed for {w}")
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
    profile = load_tables(data, "profile", [task])[task]
    sources = load_tables(data, "matrix", [w for w in TRAIN if w != task])
    return profile, sources


def describe(table):
    f = features(table)
    return str(f["rate"]) + (" burst" if f["burst"] else " steady")


def values(metrics, kernel=False):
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
            limit={"winner": 1, "full": len(GRID)}.get(selection, 2),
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
        values=values,
        mask="? ? ?" if mode.endswith("_masked") else None,
    )
    lines.append(body)
    return "\n".join(lines), {v: k for k, v in names.items()}, trace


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


def infer(client, prompt, request):
    start = time.monotonic()
    started = datetime.now(UTC).isoformat()
    try:
        reply = client.complete_text(prompt, timeout=request["timeout"], stream=request["stream"])
    except ModelError as exc:
        reply = {"error": str(exc), "status": exc.status}
    return dict(reply, started=started, seconds=round(time.monotonic() - start, 3))


def run_round(path, dataset, planned, *, client=None, request=None):
    """Freeze the trial set, all prompts and transport before the first paid call."""
    digest = hashlib.sha256(json.dumps(planned, sort_keys=True).encode()).hexdigest()
    if not path.exists():
        if client is None:
            raise ValueError("no recorded decisions")
        with path.open("x") as f:
            print(json.dumps({"dataset": dataset, "plan": digest, "request": request}), file=f)
    with path.open() as f:
        header = json.loads(next(f))
        if header["dataset"] != dataset or header["plan"] != digest:
            raise ValueError("changed data or decision plan, use a fresh round")
        if request is not None and header["request"] != request:
            raise ValueError("changed model or transport, use a fresh round")
        saved = list(map(json.loads, f))
    if len(saved) > len(planned) or any(row["plan"] != p for row, p in zip(saved, planned)):
        raise ValueError("unexpected or duplicate decision")

    if client is not None:
        with path.open("a") as f:
            for p in planned[len(saved) :]:
                reply = infer(client, p["prompt"], request)
                print(json.dumps({"plan": p, "reply": reply}), file=f, flush=True)
                config, error = answer(reply, p["mapping"], request["expected_model"])
                print(p["task"], p["mode"], p["seed"], error or config, flush=True)
                if error == "unverified_model":
                    raise ValueError(
                        "unexpected response model, check the provider before continuing"
                    )
        return

    if len(saved) != len(planned):
        raise ValueError("decision log is incomplete")
    decisions = []
    for row in saved:
        p, reply = row["plan"], row["reply"]
        config, error = answer(reply, p["mapping"], header["request"]["expected_model"])
        decisions.append(
            {
                "task": p["task"],
                "mode": p["mode"],
                "seed": p["seed"],
                "config": config,
                "error": error,
                "seconds": reply["seconds"],
                "tokens": reply.get("usage", {}).get("prompt_tokens"),
            }
        )
    return decisions


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("inspect", "infer", "score"))
    parser.add_argument("data", type=Path)
    parser.add_argument("--tasks", nargs="+", choices=TRAIN + TEST, default=TRAIN + TEST)
    parser.add_argument("--modes", nargs="+", choices=MODES, default=BASE)
    parser.add_argument("--seeds", type=int, nargs="+", default=[11, 23, 37])
    parser.add_argument("--round", default="study")
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--expected-model", help="required response identifier for infer")
    a = parser.parse_args()
    if any(len(set(group)) != len(group) for group in (a.tasks, a.modes, a.seeds)):
        parser.error("tasks, modes and seeds must not repeat")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", a.round):
        parser.error("invalid round name")
    if a.action == "infer" and (not a.expected_model or a.timeout <= 0):
        parser.error("infer requires --expected-model and a positive timeout")
    dataset = dataset_id(a.data)
    pending = plans(a.data, a.tasks, a.modes, a.seeds)
    if a.action == "inspect":
        print("dataset", dataset, "decisions", len(pending))
        print(pending[0]["prompt"])
        return

    path = a.data / (a.round + ".jsonl")
    if a.action == "infer":
        client = ChatCompletions.from_profile()
        request = {
            "requested_model": client.model,
            "expected_model": a.expected_model,
            "reasoning_effort": client.reasoning_effort,
            "stream": a.stream,
            "timeout": a.timeout,
        }
        run_round(path, dataset, pending, client=client, request=request)
        return

    decisions = run_round(path, dataset, pending)
    tables = load_tables(a.data, "matrix", a.tasks)
    for task in a.tasks:
        profile, sources = history(a.data, task)
        if features(profile) != features(tables[task]):
            raise ValueError(f"{task} profile and scoring workloads disagree")
        decisions.extend(baselines(task, sources, neighbors(profile, sources)[0]))
    save_scores(path.with_suffix(".csv"), evaluate(tables, decisions))


if __name__ == "__main__":
    main()
