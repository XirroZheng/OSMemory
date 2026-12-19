"""One independent adaptive search for each (target, menu seed, history condition)."""

import random
import time
from datetime import UTC, datetime

from client.chat import ModelError
from interface.tuning import render_history
from retrieval.tuning import select

from .dataset import features
from .measure import GRID, REF
from .scoring import rank

MODES = ("full", "masked", "winner", "none")


def values(m):
    return f"{m['p99_ms']:.2f} {m['ontime_pct']:.3f} {m['batch_p05']:.0f}"


def describe(table):
    f = features(table)
    return str(f["rate"]) + (" burst" if f["burst"] else " steady")


def plan(task, seed, mode, sources, profile):
    """The target grid is deliberately absent. Each arm gets the same randomized layout."""
    if mode not in MODES or task in sources:
        raise ValueError("invalid condition or target")
    rng = random.Random(f"{task}-{seed}")
    order = list(range(len(GRID)))
    rng.shuffle(order)
    labels = {i: chr(65 + j) for j, i in enumerate(order)}
    keys = sorted(sources)
    rng.shuffle(keys)
    selected = {}
    if mode != "none":
        selected = select(
            sources, target=task, sources=keys, rank=rank, limit=1 if mode == "winner" else len(GRID)
        )
    winners = {source.winner for source in selected.values()}
    text, trace = render_history(
        selected, labels=labels, describe=lambda w: describe(sources[w]) + " GET/s",
        values=values, hidden_keys=set(labels) - winners if mode == "masked" else (),
        mask="? ? ?",
    )
    menu = " ".join(f"{label}={GRID[i][0]}/{GRID[i][1]}" for i, label in labels.items())
    ref = profile[REF].metrics
    lines = [
        "Tune Redis GET after a workload change. Choose ONE new setting for the next trial.",
        "Redis and a busy batch job share one logical CPU in sibling cgroups. Redis quota 60% "
        "of the period. Batch weight 100, no cap. Steady is uniform. Burst repeats 3x for "
        "40ms then 0.5x for 160ms every 200ms.",
        "Find a near-minimum p99 in as few trials as possible. Require ontime >=99% "
        "(100ms deadline) and batch >=3500 (5th percentile work units per 100ms).",
        "Menu letter=period_ms/weight: " + menu,
        "Columns: letter p99_ms ontime_pct batch. * marks the source winner. ? means hidden.",
        "Source histories (medians of three measurements):", text,
        f"Target {describe(profile)} GET/s. Initial measurement: {labels[REF]} {values(ref)} "
        f"(throttled periods {ref['throttled_pct']:.1f}%, CPU pressure {ref['pressure_pct']:.1f}%).",
    ]
    return dict(task=task, seed=seed, mode=mode, prefix="\n".join(lines),
                menu={label: i for i, label in labels.items()}, evidence=trace,
                initial=profile[REF].samples[0].trial.trial_id)


def next_prompt(item, feedback, budget):
    """Only completed trials from this trajectory can appear in feedback."""
    menu = item["menu"]
    remaining = [key for key, i in menu.items() if i != REF and key not in feedback]
    lines = [item["prefix"], "New target trials in order:"]
    lines.extend(f"{label} {values(m)}" for label, m in feedback.items())
    lines.append(f"Trial {len(feedback)+1} of {budget}. Return only one unused letter from: "
                 + " ".join(remaining))
    return "\n".join(lines)


def decode(item, feedback, reply, expected):
    if "error" in reply:
        return None, reply["error"]
    if reply["model"] != expected:
        return None, "unverified_model"
    label = reply["raw"].strip()
    if reply["finish"] != "stop" or label not in item["menu"]:
        return None, "invalid_choice"
    if label in feedback or item["menu"][label] == REF:
        return None, "repeat"
    return label, None


def ask(client, prompt, request):
    started = datetime.now(UTC).isoformat()
    start = time.monotonic()
    try:
        reply = client.complete_text(prompt, timeout=request["timeout"], stream=request["stream"])
    except ModelError as exc:
        reply = {"error": str(exc), "status": exc.status}
    return dict(reply, started=started, seconds=round(time.monotonic() - start, 3))
