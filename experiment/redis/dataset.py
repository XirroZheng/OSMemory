"""Bind a source archive and independent Redis target measurements to one replay."""

import hashlib
import json

from memory import MemoryReader
from retrieval.tuning import aggregate

from .measure import BLOCKS, GRID, METRICS, OBJECTIVE, REF, TEST, TRAIN, config_id, jobs, trial_digest


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).hexdigest()


def read_stage(folder, workloads, stage):
    samples = MemoryReader(folder / "memory").trials(
        experiment="redis", workloads=workloads, objective=OBJECTIVE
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
    env = {s: json.loads((data / s / "environment.json").read_text())
           for s in ("profile", "matrix", "validation")}
    profile = env["profile"]
    for key in ("cap", "seconds", "warm", "boot", "kernel", "python", "git", "status", "sha256"):
        if any(manifest[key] != profile[key] for manifest in env.values()):
            raise ValueError(f"target stages disagree on {key}")
    if len({manifest["seed"] for manifest in env.values()}) != len(env):
        raise ValueError("use independent target seeds")
    tables = {}
    for stage, manifest in env.items():
        tables[stage], actual = read_stage(data / stage, TEST, stage)
        if stage != manifest["stage"] or actual != manifest["trials"]:
            raise ValueError(f"changed {stage} data")
    sources, history = read_stage(data / "sources", TRAIN, "sources")
    specs = {w: {"rate": rate, "burst": burst}
             for _, w, rate, burst, _ in jobs("sources", profile["cap"], 0)}
    if any(features(sources[w]) != specs[w] for w in TRAIN):
        raise ValueError("source rates or patterns disagree with the study design")
    for _, w, rate, burst, _ in jobs("profile", profile["cap"], profile["seed"]):
        expected = {"rate": rate, "burst": burst}
        if any(features(tables[s][w]) != expected for s in env):
            raise ValueError(f"mismatched workload {w}")
        if any(features(table) == expected for table in sources.values()):
            raise ValueError("target present in source archive")
    return sources, tables["profile"], tables["matrix"], tables["validation"], digest([history, env])
