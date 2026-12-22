"""Shared design of the tuning study. Independent of service execution and offline scores."""

import hashlib
import itertools
import json
import random
from dataclasses import asdict

GRID = list(itertools.product([10, 50, 100], [50, 100, 200, 400]))
REF = GRID.index((50, 100))
TRAIN = ("R1", "R2", "R3", "R4")
# Each source is the immediately preceding workload for exactly one transition.
TRANSITIONS = {
    "R17": ("R1", 68, 1),
    "R18": ("R2", 68, 0),
    "R19": ("R3", 74, 1),
    "R20": ("R4", 74, 0),
}
TEST = tuple(TRANSITIONS)
BLOCKS = {"sources": (1, 2, 3), "profile": (0,), "matrix": (1, 2, 3, 4, 5), "validation": (1, 2, 3, 4, 5)}

CANDIDATE_MODES = ("relative", "absolute", "masked")
DEFAULT_MODES = ("masked", "winner", "placebo")
MODES = (*DEFAULT_MODES, "relative", "absolute", "top2", "full")

OBJECTIVE = "min-p99-ms.ontime100ms-ge99.batch-p05-ge3500"
METRICS = ("p99_ms", "ontime_pct", "batch_p05", "throttled_pct", "pressure_pct")


def config_id(settings):
    quota, period = map(int, settings["cpu.max"].split())
    if period % 1000 or quota * 5 != period * 3:
        raise ValueError("unexpected foreground quota")
    return GRID.index((period // 1000, int(settings["cpu.weight"])))


def rank(metrics):
    ok, bg = metrics["ontime_pct"], metrics["batch_p05"]
    deficit = max(99 - ok, 0) / 99 + max(3500 - bg, 0) / 3500
    return deficit, metrics["p99_ms"]


def block_seeds(seed, block):
    """Seeds for the configuration order and request stream in a measurement block."""
    return seed + block, seed + 137 * block


def workloads(stage, cap):
    if stage == "sources":
        return [(w, cap * (50, 80)[i // 2] // 100, i % 2) for i, w in enumerate(TRAIN)]
    return [(w, cap * pct // 100, burst) for w, (_, pct, burst) in TRANSITIONS.items()]


def starting_configs(sources):
    """Use only the predecessor's feasible measurements to choose the deployed setting."""
    starts = {}
    for task, (prior, _, _) in TRANSITIONS.items():
        table = sources[prior]
        best = min(table, key=lambda i: (rank(table[i].metrics), i))
        if rank(table[best].metrics)[0]:
            raise ValueError(f"no feasible predecessor for {task}")
        starts[task] = best
    return starts


def jobs(mode, cap, seed, *, starts=None):
    if mode == "ladder":
        for rate in range(10000, 540001, 10000):
            yield 0, "C", rate, 0, REF
        return
    traffic = workloads(mode, cap)
    if mode == "profile":
        if not starts or starts.keys() != TRANSITIONS.keys():
            raise ValueError("profile requires the deployed setting of each predecessor")
        for w, rate, burst in traffic:
            yield 0, w, rate, burst, starts[w]
        return
    for b in BLOCKS[mode]:
        block = [(*w, i) for w in traffic for i in range(len(GRID))]
        order_seed, _ = block_seeds(seed, b)
        random.Random(order_seed).shuffle(block)
        for item in block:
            yield b, *item


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).hexdigest()


def trial_digest(samples):
    """Bind one workload's results and endpoint IDs, independent of read order."""
    rows = sorted(samples, key=lambda s: s.trial.trial_id)
    return digest([asdict(s) for s in rows])
