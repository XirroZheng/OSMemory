"""Validate source and target grids for a single service before replay."""

import json

from memory import MemoryReader
from retrieval.tuning import aggregate

from .protocol import (
    BLOCKS,
    GRID,
    METRICS,
    OBJECTIVE,
    PATTERNS,
    TEST,
    TRAIN,
    block_seeds,
    config_id,
    digest,
    starting_configs,
    trial_digest,
    workloads,
)
from .services import SERVICES


def read_stage(folder, workloads, stage, service, blocks):
    samples = MemoryReader(folder / "memory").trials(
        experiment=service, workloads=workloads, objective=OBJECTIVE
    )
    tables = aggregate(samples, config_key=config_id, blocks=blocks)
    manifest = {}
    count = 1 if stage == "profile" else len(GRID)
    for w in workloads:
        table = tables.get(w, {})
        if len(table) != count:
            raise ValueError(f"incomplete grid for {w}")
        if any(row.metrics.keys() != set(METRICS) or row.metrics["p99_ms"] <= 0 for row in table.values()):
            raise ValueError(f"invalid measurements for {w}")
        manifest[w] = trial_digest(s for row in table.values() for s in row.samples)
    return tables, manifest


def features(table):
    return next(iter(table.values())).samples[0].trial.features


def check_records(group, service, stage, specs, seen):
    for w, table in group.items():
        f = features(table)
        if (
            f.get("service", service) != service
            or f["burst"] not in range(len(PATTERNS))
            or f["rate"] <= 0
            or (specs is not None and specs[w] != f)
        ):
            raise ValueError(f"mismatched {stage} workload")
        for row in table.values():
            for sample in row.samples:
                ids = {sample.trial.trial_id, sample.before, sample.after}
                if len(ids) != 3 or not seen.isdisjoint(ids):
                    raise ValueError(f"{stage} reuses trials or snapshots")
                seen.update(ids)


def collection(data):
    """Turn a complete measurement run into the same stage references as a replay."""
    env = {s: json.loads((data / s / "environment.json").read_text()) for s in BLOCKS}
    profile = env["profile"]
    service = profile["service"]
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
    stages = []
    orders, requests = set(), set()
    for stage, manifest in env.items():
        for block in BLOCKS[stage]:
            order, request = block_seeds(manifest["seed"], block)
            # Python seeds the shuffle with an absolute integer. The driver uses unsigned int.
            order, request = abs(order), request % (1 << 32)
            if request in requests or (stage != "profile" and order in orders):
                raise ValueError("use independent shuffle and request seeds across blocks")
            requests.add(request)
            if stage != "profile":
                orders.add(order)
        names = TRAIN if stage == "sources" else TEST
        if manifest["stage"] != stage or set(manifest["trials"]) != set(names):
            raise ValueError(f"changed {stage} data")
        specs = {
            w: {"service": service, "rate": rate, "burst": burst}
            for w, rate, burst in workloads(stage, profile["cap"])
        }
        stages.append(
            {
                "stage": stage,
                "path": stage,
                "blocks": BLOCKS[stage],
                "trials": manifest["trials"],
                "specs": specs,
            }
        )
    return service, stages, digest(env)


def load(data):
    """Read a collection directory or a frozen list of stages from several archives."""
    data_is_collection = data.is_dir()
    if not data_is_collection:
        archive = json.loads(data.read_text())
        service, stages, fingerprint = archive["service"], archive["stages"], digest(archive)
        data = data.parent
    else:
        service, stages, fingerprint = collection(data)
    if service not in SERVICES:
        raise ValueError("unknown service")
    tables = {stage: {} for stage in BLOCKS}
    seen = set()
    for entry in stages:
        stage, pinned = entry["stage"], entry["trials"]
        if stage not in tables or not pinned or tables[stage].keys() & pinned.keys():
            raise ValueError("invalid or duplicate stage workload")
        if stage == "sources" and len(entry["blocks"]) != len(BLOCKS["sources"]):
            raise ValueError("prompt requires three source measurements per configuration")
        if stage == "profile" and tuple(entry["blocks"]) != BLOCKS["profile"]:
            raise ValueError("expected one profile measurement")
        group, actual = read_stage(data / entry["path"], list(pinned), stage, service, entry["blocks"])
        if actual != pinned:
            raise ValueError(f"changed {stage} data")
        check_records(group, service, stage, entry.get("specs"), seen)
        tables[stage].update(group)
    sources, profiles = tables["sources"], tables["profile"]
    targets, validation = tables["matrix"], tables["validation"]
    if (
        set(sources) != set(TRAIN)
        or not profiles
        or profiles.keys() != targets.keys()
        or sources.keys() & targets.keys()
        or not validation.keys() <= targets.keys()
    ):
        raise ValueError("expected disjoint sources and paired profiles and targets")

    if data_is_collection:
        for task, start in starting_configs(sources).items():
            if set(profiles[task]) != {start}:
                raise ValueError(f"profile does not match predecessor winner for {task}")

    def traffic(table):
        f = features(table)
        return f["rate"], f["burst"]

    source_loads = {traffic(t) for t in sources.values()}
    for w, profile in profiles.items():
        if "/" in w:
            raise ValueError("task IDs must be safe log file names")
        if traffic(profile) in source_loads or any(
            traffic(group[w]) != traffic(profile) for group in (targets, validation) if w in group
        ):
            raise ValueError(f"invalid target workload {w}")
    return service, sources, profiles, targets, validation, fingerprint
