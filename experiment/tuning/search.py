"""One independent adaptive search for each (target, menu seed, history condition)."""

import random
import re
import time
from datetime import UTC, datetime
from decimal import Decimal

from client import ModelError
from interface.tuning import render_history
from retrieval.tuning import select

from .dataset import features
from .protocol import GRID, MODES, PATTERNS, rank


def performance(m):
    return f"{m['p99_ms']:.4f}", f"{m['ontime_pct']:.3f}", f"{m['batch_p05']:.0f}"


def values(m, reference=None, mode=None):
    columns = performance(m)
    if mode == "delta" and reference is not None:
        # Compute differences from the displayed numbers without disclosing extra precision.
        pairs = zip(columns, performance(reference), strict=True)
        columns += tuple(f"{Decimal(x) - Decimal(y):+f}" for x, y in pairs)
    if mode == "state":
        columns += (f"{m['throttled_pct']:.1f}", f"{m['pressure_pct']:.1f}")
    return " ".join(columns)


def describe(table):
    f = features(table)
    return f"{f['rate']} {PATTERNS[f['burst']]} GET/s"


def history(task, mode, sources, labels, rng):
    if mode == "current":
        return [], []
    keys = sorted(sources)
    rng.shuffle(keys)
    limit = {"winner": 1, "full": len(GRID)}.get(mode, 2)
    selected = select(sources, target=task, sources=keys, rank=rank, limit=limit)
    text, trace = render_history(
        selected,
        labels=labels,
        describe=lambda w: describe(sources[w]),
        values=lambda m, ref: values(m, ref, mode),
    )
    header = "Source histories use medians of three measurements. * marks each source winner."
    if mode == "delta":
        header += (
            " The runner-up also shows its values minus the winner's in p99 ms,"
            " ontime percentage points and batch work units."
        )
    if mode == "state":
        header += " Each row adds throttled_pct (throttled periods) and pressure_pct (CPU pressure)."
    return [header, text], trace


def plan(service, task, seed, mode, sources, profile):
    """The target grid is deliberately absent. Each arm gets the same randomized layout."""
    if mode not in MODES:
        raise ValueError("invalid condition")
    (start,) = profile
    rng = random.Random(f"{task}-{seed}")
    order = list(range(len(GRID)))
    rng.shuffle(order)
    labels = {i: f"A{j:02d}" for j, i in enumerate(order, 1)}
    block, trace = history(task, mode, sources, labels, rng)
    menu = " ".join(f"{label}={'/'.join(map(str, GRID[i]))}" for i, label in labels.items())
    ref = profile[start].metrics
    name = service.capitalize()
    lines = [
        f"Tune {name} GET after a workload change. Choose ONE new setting for the next trial.",
        (
            f"{name} and a busy batch job share one logical CPU in sibling cgroups. "
            f"{name} quota is a percentage of each period. Batch weight 100, no cap. "
            "Steady is uniform. Every 200ms, burst runs at 3x the mean for 40ms then 0.5x for 160ms. "
            "Pulse runs at 2x the mean for 50ms then 2/3x for 150ms every 200ms."
        ),
        (
            "Find a near-minimum p99 in as few trials as possible. Require ontime >=99% "
            "(100ms deadline) and batch >=3500 (5th percentile work units per 100ms)."
        ),
        "Menu label=period_ms/weight/quota_pct: " + menu,
        "Columns: label p99_ms ontime_pct batch.",
        *block,
        (
            f"Target {describe(profile)}. Initial measurement: {labels[start]} {values(ref)} "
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
    lines.append(f"Trial {len(feedback) + 1} of {budget}. Allowed labels: " + " ".join(remaining))
    lines.append("Respond in one line: FINAL=Axx where Axx is one allowed label. No explanation.")
    return "\n".join(lines)


def decode(item, feedback, reply, expected):
    if "error" in reply:
        return None, reply["error"]
    if reply["model"] != expected:
        return None, "unverified_model"
    label = reply["raw"].strip()
    if label.count("FINAL=") == 1:
        match = re.fullmatch(r"FINAL=(A[0-9]{2})", label.splitlines()[-1].strip())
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
