"""Measure one service inside a fresh, CPU-delegated systemd unit. See README."""

import argparse
import hashlib
import json
import os
import platform
import random
import subprocess as sp
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path

import collection
from memory.store import sync
from memory.trials import ArchivedTrial, Trial, record_trial

from . import services
from .dataset import read_stage
from .protocol import (
    BLOCKS,
    GRID,
    METRICS,
    OBJECTIVE,
    TRAIN,
    TRANSITIONS,
    block_seeds,
    config_id,
    jobs,
    starting_configs,
    trial_digest,
    workloads,
)

FIELDS = ["linux.cgroup.cpu." + x for x in ("max", "weight", "stat", "pressure")]


def check_settings(ctx, readback, batch_weight=None):
    actual = {
        r["parameter_id"].removeprefix("linux.cgroup."): r["value"]
        for r in ctx["records"]
        if r["parameter_id"] in FIELDS[:2] and Path(r["target"]["locator"]["path"]).name == "foreground"
    }
    if actual != readback:
        raise ValueError("foreground settings changed during measurement")
    if batch_weight is not None:
        weights = [r["value"] for r in ctx["records"] if r["parameter_id"] == FIELDS[1]
                   and Path(r["target"]["locator"]["path"]).name == "batch"]
        if weights != [str(batch_weight)]:
            raise ValueError("batch weight changed during measurement")


def trial_result(row):
    if config_id(row["settings"]) != row["config"]:
        raise ValueError("configuration disagrees with readback")
    cpu = row["foreground"]
    a, b = map(datetime.fromisoformat, row["endpoints"])
    if (
        row["n"] <= 0
        or not 0 <= row["late"] <= row["n"]
        or row["p99"] <= 0
        or b <= a
        or not row["progress"]
        or cpu["nr_periods"] <= 0
    ):
        raise ValueError("invalid service measurement")
    values = (
        row["p99"],
        100 * (1 - row["late"] / row["n"]),
        sorted(row["progress"])[(len(row["progress"]) - 1) // 20],
        100 * cpu["nr_throttled"] / cpu["nr_periods"],
        cpu["psi_usec"] / 10000 / (b - a).total_seconds(),
    )
    return Trial(
        row["trial"],
        row["workload"],
        OBJECTIVE,
        row["block"],
        {k: row[k] for k in ("service", "rate", "burst")},
        row["settings"],
        dict(zip(METRICS, values, strict=True)),
    )


def command(*args):
    return sp.check_output(args, text=True).strip()


def cpu_groups():
    path = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().split("::")[1].strip().lstrip("/")
    if not path.name.endswith(".service") or (path / "cgroup.procs").read_text().split() != [
        str(os.getpid())
    ]:
        raise RuntimeError("run in a new delegated service")
    groups = [path / name for name in ("driver", "foreground", "batch")]
    for g in groups:
        g.mkdir()
    (groups[0] / "cgroup.procs").write_text(str(os.getpid()))
    (path / "cgroup.subtree_control").write_text("+cpu")
    os.sched_setaffinity(0, {0})
    return groups


def attach(group):
    os.sched_setaffinity(0, {1})
    (group / "cgroup.procs").write_text(str(os.getpid()))


def counters(ctx, group):
    rows = {
        r["parameter_id"].split(".")[-1]: r["value"]
        for r in ctx["records"]
        if Path(r["target"]["locator"]["path"]).name == group.name
    }
    values = {k: int(v) for k, v in (line.split() for line in rows["stat"].splitlines())}
    values["psi_usec"] = int(rows["pressure"].splitlines()[0].split("total=")[1])
    return values


@contextmanager
def _windows(args):
    """Own one service and its delegated CPU groups for a series of measurements."""
    out = args.output.resolve()
    out.mkdir(exist_ok=args.mode == "online")
    manifest = out / "environment.json"
    if manifest.exists() or (out / "rows.jsonl").exists():
        raise FileExistsError(f"measurement already exists in {out}")
    driver, fg, bg = cpu_groups()
    sample = collection.prepare(*FIELDS, sources=("cgroup",), cgroups=(fg, bg), discovery="off")

    def capture():
        ctx = sample()
        if ctx["status"] != "complete" or len(ctx["records"]) != 8:
            raise RuntimeError(str(ctx["issues"]))
        return ctx

    def steal():
        return int(Path("/proc/stat").read_text().splitlines()[0].split()[8])

    def configure(i):
        if type(i) is not int or not 0 <= i < len(GRID):
            raise ValueError("configuration outside the grid")
        ms, weight, quota_pct = GRID[i]
        readback = {}
        for file, value in {
            "cpu.max": f"{10 * quota_pct * ms} {1000 * ms}",
            "cpu.weight": str(weight),
        }.items():
            (fg / file).write_text(value)
            readback[file] = (fg / file).read_text().strip()
            if readback[file] != value:
                raise RuntimeError("CPU settings not applied")
        return readback

    repo = Path(collection.__file__).resolve().parents[1]
    files = [
        Path(__file__),
        Path(__file__).with_name("protocol.py"),
        Path(services.__file__),
        Path(__file__).with_name("load.c"),
        args.load,
        args.binary,
    ]
    env = {
        "stage": args.mode,
        "cap": args.cap,
        "warm": args.warm,
        "seconds": args.seconds,
        "seed": args.seed,
        "kernel": platform.release(),
        "python": sys.version,
        "os": platform.freedesktop_os_release()["PRETTY_NAME"],
        "exe": sys.executable,
        "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "cpu": command("lscpu"),
        "mem": Path("/proc/meminfo").read_text().splitlines()[:3],
        "load": command("uptime"),
        "service": args.service,
        "version": services.version(args.service, args.binary),
        "compiler": command("gcc", "--version"),
        "git": command("git", "-C", repo, "rev-parse", "HEAD"),
        "status": command("git", "-C", repo, "status", "--short"),
        "sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
        "limits": {
            str(g): {
                f.name: f.read_text().strip()
                for f in (
                    g / "cpu.max",
                    g / "cpu.weight",
                    g / "cpuset.cpus.effective",
                    g / "cpu.max.burst",
                    g / "memory.max",
                )
                if f.exists()
            }
            for g in [fg, bg, driver, fg.parent, fg.parent.parent]
        },
        "args": sys.argv,
    }
    samples = {}
    stores = set()
    with manifest.open("x") as f:
        json.dump(env, f, indent=2)
    with ExitStack() as stack:
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        counter = tmp / "counter"

        def spawn(g, *argv):
            # This driver is single-threaded. Bind before the service starts any threads.
            p = stack.enter_context(
                sp.Popen(argv, cwd=tmp, preexec_fn=lambda: attach(g))  # noqa: PLW1509
            )
            stack.callback(p.terminate)
            return p

        server, sock = services.start(args.service, args.binary, tmp, lambda *cmd: spawn(fg, *cmd))
        worker = spawn(bg, args.load, "background", counter)
        results = stack.enter_context((out / "rows.jsonl").open("x"))
        driver_args = (args.load, args.service, sock, counter)

        def measure(block, name, rate, burst, i, seed, *, prior=None, root=None, batch_weight=None):
            root = out / "memory" if root is None else Path(root).resolve()
            if batch_weight is not None:
                (bg / "cpu.weight").write_text(str(batch_weight))
            readback = configure(i)
            if prior is not None:
                old_rate, old_burst = prior
                command(*driver_args, str(old_rate), str(old_burst), str(seed), str(args.seconds))
            cmd = (*driver_args, str(rate), str(burst), str(seed))
            if args.warm:
                command(*cmd, str(args.warm))
            time.sleep(0.05 + random.Random(seed).random() * 0.1)
            pre = capture()
            check_settings(pre, readback, batch_weight)
            before = steal()
            y = json.loads(command(*cmd, str(args.seconds)))
            stolen = steal() - before
            post = capture()
            check_settings(post, readback, batch_weight)
            if worker.poll() is not None or server.poll() is not None or pre["observer"] != post["observer"]:
                raise RuntimeError("instance changed")
            row = dict(
                trial=uuid.uuid4().hex,
                service=args.service,
                block=block,
                workload=name,
                rate=rate,
                burst=burst,
                config=i,
                seed=seed,
                settings=readback,
                steal_ticks=stolen,
                **y,
            )
            if batch_weight is not None:
                row["batch_weight"] = batch_weight
            if args.mode == "online" or batch_weight is not None:
                row["store"] = os.path.relpath(root, out)
                row["prior"] = prior
            elif prior is not None:
                row["predecessor"] = TRANSITIONS[name][0]
            for g in (fg, bg):
                old, new = (counters(c, g) for c in (pre, post))
                row[g.name] = {k: v - old[k] for k, v in new.items()}
            row["endpoints"] = [pre["finished_at"], post["started_at"]]
            trial = trial_result(row)
            row["snapshots"] = record_trial(pre, post, trial, root=root, experiment=args.service)
            stores.add(root)
            archived = ArchivedTrial(trial, *row["snapshots"])
            samples.setdefault(name, []).append(archived)
            print(json.dumps(row), file=results, flush=True)
            print(
                block,
                name,
                rate,
                i,
                round(y["p99"], 3),
                round(y["send99"], 3),
                round(y["late"] / y["n"], 4),
                row["foreground"]["nr_throttled"],
                flush=True,
            )
            return archived, row

        yield measure
    for store in stores:
        sync(store)
    env["trials"] = {w: trial_digest(group) for w, group in samples.items()}
    manifest.write_text(json.dumps(env, indent=2))


@contextmanager
def live(args):
    """Yield a single-window actuator. Each call returns the trial and its L3 endpoints."""
    with _windows(args) as measure:

        def take(block, name, rate, burst, i, seed, *, prior=None, root=None, batch_weight=None):
            archived, _ = measure(block, name, rate, burst, i, seed, prior=prior, root=root,
                                  batch_weight=batch_weight)
            return archived

        yield take


def run(args):
    out = args.output.resolve()
    starts = None
    if args.mode == "profile":
        folder = out.parent / "sources"
        source_env = json.loads((folder / "environment.json").read_text())
        tables, actual = read_stage(folder, TRAIN, "sources", args.service, BLOCKS["sources"])
        if source_env["trials"] != actual or source_env["cap"] != args.cap:
            raise ValueError("profile requires the matching source archive")
        starts = starting_configs(tables)
        previous = {w: (rate, burst) for w, rate, burst in workloads("sources", args.cap)}
    with _windows(args) as measure:
        for b, name, rate, burst, i in jobs(args.mode, args.cap, args.seed, starts=starts):
            _, seed = block_seeds(args.seed, b)
            prior = previous[TRANSITIONS[name][0]] if starts is not None else None
            _, row = measure(b, name, rate, burst, i, seed, prior=prior)
            if args.mode == "ladder" and (
                row["late"] > 0.01 * row["n"] or row["elapsed_s"] > args.seconds + 0.1
            ):
                break


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=("ladder", *BLOCKS))
    p.add_argument("output", type=Path)
    p.add_argument("--load", type=Path, required=True)
    p.add_argument("--service", choices=services.SERVICES, required=True)
    p.add_argument("--binary", type=Path, required=True)
    p.add_argument("--cap", type=int)
    p.add_argument("--warm", type=int, default=1)
    p.add_argument("--seconds", type=int, default=4)
    p.add_argument("--seed", type=int, required=True)
    args = p.parse_args()
    # Some packages select the service by argv[0], even when it is a symlink.
    args.binary = args.binary.absolute()
    args.load = args.load.resolve(strict=True)
    if not 1 <= args.seconds <= 60 or not 0 <= args.warm <= 60:
        p.error("load requires 1–60 seconds and 0–60 seconds of warmup")
    if args.mode != "ladder" and (
        not args.cap
        or any(not 5 <= rate <= 1_000_000 or rate % 5 for _, rate, _ in workloads(args.mode, args.cap))
    ):
        p.error("choose --cap yielding valid GET rates (multiples of 5 up to 1000000)")
    run(args)
