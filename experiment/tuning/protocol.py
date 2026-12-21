"""Shared design of the tuning study. Independent of service execution and offline scores."""

import hashlib
import itertools
import json
import random
from dataclasses import asdict

GRID = list(itertools.product([10, 50, 100], [50, 100, 200, 400]))
REF = GRID.index((50, 100))
TRAIN = ("R1", "R2", "R3", "R4")
TEST = ("R15", "R16")
BLOCKS = {"sources": (1, 2, 3), "profile": (0,), "matrix": (1, 2, 3, 4, 5), "validation": (1, 2, 3, 4, 5)}

CANDIDATE_MODES = ("relative", "absolute", "masked")
DEFAULT_MODES = (*CANDIDATE_MODES, "winner")
MODES = (*DEFAULT_MODES, "top2", "full")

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


def jobs(mode, cap, seed):
    if mode == "ladder":
        for rate in range(10000, 540001, 10000):
            yield 0, "C", rate, 0, REF
        return
    # Sources and targets are collected separately. A test workload never joins the archive of sources.
    if mode == "sources":
        workloads = [(w, cap * (50, 80)[i // 2] // 100, i % 2) for i, w in enumerate(TRAIN)]
    else:
        workloads = [(w, cap * permille // 1000, 1) for w, permille in zip(TEST, (625, 725), strict=True)]
    if mode == "profile":
        for workload in workloads:
            yield 0, *workload, REF
        return
    for b in BLOCKS[mode]:
        block = [(*w, i) for w in workloads for i in range(len(GRID))]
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
