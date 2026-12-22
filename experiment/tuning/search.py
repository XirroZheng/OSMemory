"""One independent adaptive search for each (target, menu seed, history condition)."""

import random
import re
import time
from datetime import UTC, datetime

from client import ModelError
from interface.tuning import render_history
from retrieval.tuning import select, select_shift

from .dataset import features
from .protocol import CANDIDATE_MODES, GRID, MODES, rank


def values(m, reference=None):
    latency = f"{m['p99_ms']:.2f}"
    if reference is not None:
        latency = f"{100 * (m['p99_ms'] / reference['p99_ms'] - 1):+.2f}%"
    return f"{latency} {m['ontime_pct']:.3f} {m['batch_p05']:.0f}"


def describe(table):
    f = features(table)
    return str(f["rate"]) + (" burst" if f["burst"] else " steady")


def traffic_pairs(sources, target_burst):
    """At each source rate compare the opposite pattern with the target pattern."""
    by_rate = {}
    for name, table in sources.items():
        f = features(table)
        pair = by_rate.setdefault(f["rate"], {})
        if f["burst"] in pair:
            raise ValueError("duplicate source pattern")
        pair[f["burst"]] = name
    if any(set(pair) != {0, 1} for pair in by_rate.values()):
        raise ValueError("each source rate needs steady and burst")
    return [(pair[1 - target_burst], pair[target_burst]) for pair in by_rate.values()]


def plan(service, task, seed, mode, sources, profile):
    """The target grid is deliberately absent. Each arm gets the same randomized layout."""
    if mode not in MODES or task in sources:
        raise ValueError("invalid condition or target")
    (start,) = profile
    rng = random.Random(f"{task}-{seed}")
    order = list(range(len(GRID)))
    rng.shuffle(order)
    labels = {i: chr(65 + j) for j, i in enumerate(order)}
    keys = sorted(sources)
    rng.shuffle(keys)
    limit = {"winner": 1, "top2": 2}.get(mode, len(GRID))
    selected = select(sources, target=task, sources=keys, rank=rank, limit=limit)
    history_labels = labels
    if mode in CANDIDATE_MODES or mode == "placebo":
        # The candidate is fixed across all layout seeds for a service and task.
        other = random.Random(f"control:{service}:{task}:2701").choice if mode == "placebo" else None
        selected = select_shift(
            selected,
            pairs=traffic_pairs(sources, features(profile)["burst"]),
            feasible=lambda m: rank(m)[0] == 0,
            exclude={start},
            choose_alternative=other,
        )
        # Different candidates must occupy the same row, independent of their menu letters.
        history_labels = {s.winner: labels[s.winner] for s in selected.values()} | labels
    hidden = set()
    if mode in ("masked", "placebo"):
        hidden = {k for src in selected.values() for k in src.rows if k != src.winner}
    text, trace = render_history(
        selected,
        labels=history_labels,
        describe=lambda w: describe(sources[w]) + " GET/s",
        values=lambda m, ref: values(m, ref if mode == "relative" else None),
        hidden_keys=hidden,
        mask="? ? ?",
    )
    menu = " ".join(f"{label}={GRID[i][0]}/{GRID[i][1]}" for i, label in labels.items())
    ref = profile[start].metrics
    name = service.capitalize()
    lines = [
        f"Tune {name} GET after a workload change. Choose ONE new setting for the next trial.",
        (
            f"{name} and a busy batch job share one logical CPU in sibling cgroups. {name} quota 60% "
            "of the period. Batch weight 100, no cap. Steady is uniform. Burst repeats 3x for "
            "40ms then 0.5x for 160ms every 200ms."
        ),
        (
            "Find a near-minimum p99 in as few trials as possible. Require ontime >=99% "
            "(100ms deadline) and batch >=3500 (5th percentile work units per 100ms)."
        ),
        "Menu letter=period_ms/weight: " + menu,
        (
            "Columns: letter p99_ms ontime_pct batch. * marks the source winner. "
            "A signed % in the p99 column is the gap from that source winner, 100*(p99/winner_p99 - 1)."
        ),
        "Source histories (medians of three measurements, ? = withheld):",
        text,
        (
            f"Target {describe(profile)} GET/s. Initial measurement: {labels[start]} {values(ref)} "
            f"(throttled periods {ref['throttled_pct']:.1f}%, CPU pressure {ref['pressure_pct']:.1f}%)."
        ),
    ]
    return {
        "task": task,
        "seed": seed,
        "mode": mode,
        "prefix": "\n".join(lines),
        "menu": {label: i for i, label in labels.items()},
        "evidence": trace,
        "start": start,
        "initial": profile[start].samples[0].trial.trial_id,
    }


def next_prompt(item, feedback, budget):
    """Only completed trials from this trajectory can appear in feedback."""
    menu = item["menu"]
    remaining = [key for key, i in menu.items() if i != item["start"] and key not in feedback]
    lines = [item["prefix"], "New target trials in order:"]
    lines.extend(f"{label} {values(m)}" for label, m in feedback.items())
    lines.append(f"Trial {len(feedback) + 1} of {budget}. Allowed letters: " + " ".join(remaining))
    lines.append("Respond in one line: FINAL=X where X is one allowed letter. No explanation.")
    return "\n".join(lines)


def decode(item, feedback, reply, expected):
    if "error" in reply:
        return None, reply["error"]
    if reply["model"] != expected:
        return None, "unverified_model"
    label = reply["raw"].strip()
    if label.count("FINAL=") == 1:
        match = re.fullmatch(r"FINAL=([A-Z])", label.splitlines()[-1].strip())
        if match:
            label = match.group(1)
    if reply["finish"] != "stop" or label not in item["menu"]:
        return None, "invalid_choice"
    if label in feedback or item["menu"][label] == item["start"]:
        return None, "repeat"
    return label, None


def ask(client, prompt, request):
    """Use a fresh text request per attempt. The prompt already includes this arm's feedback."""
    started = datetime.now(UTC).isoformat()
    start = time.monotonic()
    try:
        reply = client.complete_text(
            prompt, instructions=request["instructions"], timeout=request["timeout"], stream=request["stream"]
        )
    except ModelError as exc:
        reply = {"error": str(exc), "status": exc.status}
    return dict(reply, started=started, seconds=round(time.monotonic() - start, 3))
