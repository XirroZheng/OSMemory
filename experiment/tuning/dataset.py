"""Validate source and target grids for a single service before replay."""

import hashlib
import json

from memory import MemoryReader
from retrieval.tuning import aggregate

from .measure import (
    BLOCKS,
    GRID,
    METRICS,
    OBJECTIVE,
    REF,
    TEST,
    TRAIN,
    config_id,
    jobs,
    trial_digest,
)
from .services import SERVICES


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).hexdigest()


def read_stage(folder, workloads, stage, service):
    samples = MemoryReader(folder / "memory").trials(
        experiment=service, workloads=workloads, objective=OBJECTIVE
    )
    tables = aggregate(samples, config_key=config_id, blocks=BLOCKS[stage])
    manifest = {}
    expected = {REF} if stage == "profile" else set(range(len(GRID)))
    for w in workloads:
        table = tables.get(w, {})
        if set(table) != expected:
            raise ValueError(f"incomplete grid for {w}")
        if any(row.metrics.keys() != set(METRICS) or row.metrics["p99_ms"] <= 0 for row in table.values()):
            raise ValueError(f"invalid measurements for {w}")
        manifest[w] = trial_digest(s for row in table.values() for s in row.samples)
    return tables, manifest


def features(table):
    return next(iter(table.values())).samples[0].trial.features


def load(data):
    env = {s: json.loads((data / s / "environment.json").read_text()) for s in BLOCKS}
    profile = env["profile"]
    service = profile["service"]
    if service not in SERVICES:
        raise ValueError("unknown service")
    for key in (
        "service",
        "version",
        "cap",
        "seconds",
        "warm",
        "boot",
        "kernel",
        "python",
        "git",
        "status",
        "sha256",
    ):
        if any(m[key] != profile[key] for m in env.values()):
            raise ValueError(f"measurement stages disagree on {key}")
    if len({m["seed"] for m in env.values()}) != len(env):
        raise ValueError("use independent seeds")
    tables = {}
    seen = set()
    for stage, manifest in env.items():
        workloads = TRAIN if stage == "sources" else TEST
        tables[stage], actual = read_stage(data / stage, workloads, stage, service)
        if stage != manifest["stage"] or actual != manifest["trials"]:
            raise ValueError(f"changed {stage} data")
        identities = {
            ident
            for table in tables[stage].values()
            for row in table.values()
            for sample in row.samples
            for ident in (sample.trial.trial_id, sample.before, sample.after)
        }
        if seen.intersection(identities):
            raise ValueError(f"{stage} reuses trials or snapshots from another stage")
        seen.update(identities)
        specs = {
            w: {"service": service, "rate": rate, "burst": burst}
            for _, w, rate, burst, _ in jobs(stage, profile["cap"], manifest["seed"])
        }
        if any(features(tables[stage][w]) != specs[w] for w in workloads):
            raise ValueError(f"mismatched {stage} workload")
    return tables["sources"], tables["profile"], tables["matrix"], tables["validation"], digest(env)
