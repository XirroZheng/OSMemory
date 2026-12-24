"""Shared design of the tuning study. Independent of service execution and offline scores."""

import hashlib
import itertools
import json
import random
from dataclasses import asdict

# Period in ms, CPU weight, quota as a percentage of one logical CPU.
GRID = list(itertools.product((10, 50, 100), (50, 100, 200, 400), (50, 60, 70)))
REF = GRID.index((50, 100, 60))
PATTERNS = ("steady", "burst", "pulse")
SOURCES = {
    "R1": (50, 0), "R2": (50, 1), "R3": (50, 2),
    "R4": (80, 0), "R5": (80, 1), "R6": (80, 2),
}
TRAIN = tuple(SOURCES)
# Predecessor, percent of calibrated capacity, arrival pattern.
TRANSITIONS = {
    "R21": ("R5", 48, 0),
    "R22": ("R6", 54, 1),
    "R23": ("R1", 58, 2),
    "R24": ("R2", 62, 0),
    "R25": ("R3", 68, 1),
    "R26": ("R4", 72, 2),
    "R27": ("R5", 76, 0),
    "R28": ("R1", 82, 1),
}
TEST = tuple(TRANSITIONS)
BLOCKS = {"sources": (1, 2, 3), "profile": (0,), "matrix": (1, 2, 3, 4, 5), "validation": (1, 2, 3, 4, 5)}

DEFAULT_MODES = MODES = ("current", "winner", "top2", "delta", "state", "full")

OBJECTIVE = "min-p99-ms.ontime100ms-ge99.batch-p05-ge3500"
METRICS = ("p99_ms", "ontime_pct", "batch_p05", "throttled_pct", "pressure_pct")


def config_id(settings):
    quota, period = map(int, settings["cpu.max"].split())
    if period <= 0 or period % 1000 or quota * 100 % period:
        raise ValueError("unexpected foreground quota")
    return GRID.index((period // 1000, int(settings["cpu.weight"]), quota * 100 // period))


def rank(metrics):
    ok, bg = metrics["ontime_pct"], metrics["batch_p05"]
    deficit = max(99 - ok, 0) / 99 + max(3500 - bg, 0) / 3500
    return deficit, metrics["p99_ms"]


def block_seeds(seed, block):
    """Seeds for the configuration order and request stream in a measurement block."""
    return seed + block, seed + 137 * block


def workloads(stage, cap):
    if stage == "sources":
        return [(w, cap * pct // 100, burst) for w, (pct, burst) in SOURCES.items()]
    return [(w, cap * pct // 100, burst) for w, (_, pct, burst) in TRANSITIONS.items()]


def starting_configs(sources, transitions=TRANSITIONS):
    """Use only the predecessor's feasible measurements to choose the deployed setting."""
    starts = {}
    for task, (prior, _, _) in transitions.items():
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
