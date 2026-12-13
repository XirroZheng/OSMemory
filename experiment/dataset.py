"""Capture two independent runs per pair, then replay a masked copy of one."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import random
from uuid import uuid4

import model
from memory.manager import record
from .live import LEVELS, STATS, capture

CPU, MEMORY = "linux.cgroup.cpu.max", "linux.cgroup.memory.high"
STRATA = (("cpu_shift", CPU), ("memory_shift", MEMORY),
          ("cpu_load", CPU), ("idle", CPU))
EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)


def dump(path, obj):
    with path.open("x", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def code_hash():
    root = Path(__file__).resolve().parent.parent
    h = sha256()
    for folder in ("collection", "model", "snapshot", "memory", "retrieval", "interface", "client", "experiment"):
        for file in sorted((root / folder).rglob("*.py")):
            if "runs" in file.relative_to(root).parts:
                continue
            h.update(str(file.relative_to(root)).encode())
            h.update(file.read_bytes())
    return h.hexdigest()


def _plans(rng, stratum, n):
    # Full recoveries; shifted controls have the same number of changes.
    center = rng.randrange(3, n - 3)
    outside = rng.choice([i for i in range(1, n - 1) if abs(i - center) >= 3])
    noise = set()
    if stratum.endswith("_shift"):
        slots = list(range(1, n - 1))
        rng.shuffle(slots)
        for t in slots:
            if len(noise) >= n // 10:
                break
            if abs(t - center) >= 3 and abs(t - outside) >= 2 and all(abs(t - p) >= 2 for p in noise):
                noise.add(t)
    runs = []
    for positive in (True, False):
        pulses = noise.copy()
        if positive:
            pulses.add(center)
        elif stratum.endswith("_shift"):
            pulses.add(outside)
        limited = [i in pulses for i in range(n)]
        busy = [stratum != "idle" and abs(i - center) <= 1 for i in range(n)]
        runs.append((limited, busy))
    rng.shuffle(runs)
    return center, runs


def _collect(source, key, limited, busy, interval, private):
    if source == "live":
        contexts, events = capture(key, limited, busy, interval)
        values = [{r["parameter_id"]: r["value"] for r in ctx["records"]} for ctx in contexts]
        if [v[key] for v in values] != [e["readback"] for e in events]:
            raise ValueError("controller and L2 disagree")
        dump(private, dict(events=events, contexts=contexts))
        return values
    # Synthetic values exercise replay and scoring only. No simulated workload metrics.
    values = [{key: LEVELS[key][int(low)], STATS: "usage_usec 0"} for low in limited]
    dump(private, dict(limited=limited, busy=busy, synthetic=True))
    return values


def _project(observer, key, values, index, gap):
    """Replay on a common clock so write overhead, path and acquisition order cannot leak labels."""
    at = (EPOCH + timedelta(seconds=index)).isoformat(timespec="microseconds")
    requested = [STATS] if gap == "not_requested" else [key, STATS]
    records = []
    for field in requested:
        failed = field == key and gap == "read_error"
        row = model.observation(
            observer, field, model.instance("cgroup", "sample"), model.source("cgroup", field),
            dict(observed_at=at, monotonic_ns=index * 10**9),
            None if failed else values[field], "masked" if failed else None)
        records.append(row)
    selection = model.Selection(mode="explicit", requested_ids=requested, resolved_ids={k: k for k in requested},
                                sources=["cgroup"], selectors={}, discovered_ids=requested)
    return model.context(observer, records, [], {}, selection=selection, started_at=at, finished_at=at)


def _archive(root, key, values, center, gap=None):
    experiment = uuid4().hex
    observer = model.Observer(host_id="replay", boot_id=str(uuid4()))
    target = dict(experiment=experiment, scope="cgroup", instance_id="sample", **observer)
    rows = []
    for i, v in enumerate(values):
        mask = gap if i == center else None
        ctx = _project(observer, key, v, i, mask)
        _, manifest = record(ctx, root / "index.sqlite3", root=root / "snapshots", experiment=experiment)
        rows.append(dict(snapshot_id=manifest["snapshot_id"], finished_at=ctx["finished_at"],
                         status=mask or "ok", value=None if mask else v[key]))
    return target, rows


def prepare(root, *, source, pairs, rounds, seed, interval):
    if source not in ("synthetic", "live") or pairs < 1 or rounds < 10 or not 0.01 <= interval <= 10:
        raise ValueError("source=synthetic/live, pairs >= 1, rounds >= 10, interval=0.01..10")
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    (root / "private").mkdir(mode=0o700)
    rng = random.Random(seed)
    cases = []
    for pair in range(pairs):
        stratum, key = STRATA[pair % len(STRATA)]
        center, plans = _plans(rng, stratum, rounds)
        masked = rng.randrange(2)
        for arm, (limited, busy) in enumerate(plans):
            run_id = uuid4().hex
            data = _collect(source, key, limited, busy, interval, root / "private" / (run_id + ".json"))
            if any(row[key] != LEVELS[key][int(low)] for row, low in zip(data, limited, strict=True)):
                raise ValueError("unexpected controller values")
            truth = "drop" if limited[center] else "steady"
            gaps = [None]
            if arm == masked:
                gaps.append(("read_error", "not_requested")[(pair + pair // len(STRATA)) % 2])
            for gap in gaps:
                target, rows = _archive(root, key, data, center, gap)
                cases.append(dict(pair=pair, stratum=stratum, run_id=run_id, key=key, center=center,
                                  target=target, rows=rows, truth=truth, label="unknown" if gap else truth))
        print(f"pair {pair+1}/{pairs}  {stratum}", flush=True)
    # No case label, run ID, plan or private log is passed into the model question.
    dump(root / "dataset.json", dict(source=source, seed=seed, pairs=pairs, rounds=rounds,
                                    interval=interval if source == "live" else None,
                                    code_hash=code_hash(), cases=cases))
