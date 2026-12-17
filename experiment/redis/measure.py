"""Measure Redis inside a fresh, CPU-delegated systemd unit. See README."""

import argparse
import hashlib
import itertools
import json
import os
import platform
import random
import socket
import subprocess as sp
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

import collection
from memory.trials import Trial, record_trial

GRID = list(itertools.product([10, 50, 100], [50, 100, 200, 400]))
REF = 5
FIELDS = ["linux.cgroup.cpu." + x for x in ("max", "weight", "stat", "pressure")]


OBJECTIVE = "min-p99-ms.ontime100ms-ge99.batch-p05-ge3500"
METRICS = ("p99_ms", "ontime_pct", "batch_p05", "throttled_pct", "pressure_pct")


def config_id(settings):
    quota, period = map(int, settings["cpu.max"].split())
    if period % 1000 or quota * 5 != period * 3:
        raise ValueError("unexpected Redis quota")
    return GRID.index((period // 1000, int(settings["cpu.weight"])))


def check_settings(ctx, readback):
    actual = {
        r["parameter_id"].removeprefix("linux.cgroup."): r["value"]
        for r in ctx["records"]
        if r["parameter_id"] in FIELDS[:2] and Path(r["target"]["locator"]["path"]).name == "redis"
    }
    if actual != readback:
        raise ValueError("Redis settings changed during measurement")


def trial_result(row):
    if config_id(row["settings"]) != row["config"]:
        raise ValueError("configuration disagrees with readback")
    cpu = row["redis"]
    a, b = map(datetime.fromisoformat, row["endpoints"])
    if (
        row["n"] <= 0
        or not 0 <= row["late"] <= row["n"]
        or row["p99"] <= 0
        or b <= a
        or not row["progress"]
        or cpu["nr_periods"] <= 0
    ):
        raise ValueError("invalid Redis measurement")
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
        {"rate": row["rate"], "burst": row["burst"]},
        row["settings"],
        dict(zip(METRICS, values, strict=True)),
    )


def command(*args):
    return sp.check_output(args, text=True).strip()


def cpu_groups():
    path = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().split("::")[
        1
    ].strip().lstrip("/")
    if not path.name.endswith(".service") or (path / "cgroup.procs").read_text().split() != [
        str(os.getpid())
    ]:
        raise RuntimeError("run in a new delegated service")
    groups = [path / name for name in ("driver", "redis", "batch")]
    for g in groups:
        g.mkdir()
    (groups[0] / "cgroup.procs").write_text(str(os.getpid()))
    (path / "cgroup.subtree_control").write_text("+cpu")
    os.sched_setaffinity(0, {0})
    return groups


def attach(group):
    os.sched_setaffinity(0, {1})
    (group / "cgroup.procs").write_text(str(os.getpid()))


def preload(sock):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(4)
        for _ in range(100):
            try:
                s.connect(str(sock))
                break
            except FileNotFoundError:
                time.sleep(0.02)
        with s.makefile("rb") as f:
            for i in range(0, 100000, 256):
                keys = range(i, min(i + 256, 100000))
                s.sendall(b"".join(b"SET %05d " % j + b"x" * 256 + b"\r\n" for j in keys))
                if any(f.readline() != b"+OK\r\n" for _ in keys):
                    raise RuntimeError("preload failed")


def jobs(mode, cap, blocks):
    if mode == "ladder":
        for rate in range(40000, 540001, 40000):
            yield 0, "C", rate, 0, REF
        return
    workloads = [
        ("R1", cap // 2, 0),
        ("R2", cap // 2, 1),
        ("R3", cap * 4 // 5, 0),
        ("R4", cap * 4 // 5, 1),
    ]
    if mode in ("midpoint", "midprofile"):
        workloads = [("R5", cap * 13 // 20, 0), ("R6", cap * 13 // 20, 1)]
    if mode in ("profile", "midprofile"):
        for w in workloads:
            yield 0, *w, REF
        return
    grid = range(len(GRID))
    if mode == "confirm":
        workloads = [("R6", cap * 13 // 20, 1)]
        grid = [2, 3, 6, 7, 10, 11]
    if mode == "pilot":
        workloads = workloads[::3]
        grid = [0, 3, 5, 8, 11]
    for b in range(1, blocks + 1):
        block = [(*w, i) for w in workloads for i in grid]
        random.Random(971 + b).shuffle(block)
        for item in block:
            yield b, *item


def counters(ctx, group):
    rows = {
        r["parameter_id"].split(".")[-1]: r["value"]
        for r in ctx["records"]
        if Path(r["target"]["locator"]["path"]).name == group.name
    }
    values = {k: int(v) for k, v in (line.split() for line in rows["stat"].splitlines())}
    values["psi_usec"] = int(rows["pressure"].splitlines()[0].split("total=")[1])
    return values


def run(args):
    out = args.output.resolve()
    out.mkdir()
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
        ms, weight = GRID[i]
        readback = {}
        for file, value in {
            "cpu.max": f"{600 * ms} {1000 * ms}",
            "cpu.weight": str(weight),
        }.items():
            (fg / file).write_text(value)
            readback[file] = (fg / file).read_text().strip()
            if readback[file] != value:
                raise RuntimeError("CPU settings not applied")
        return readback

    root = Path(collection.__file__).resolve().parents[1]
    files = [Path(__file__), Path(__file__).with_name("load.c"), args.load, args.redis]
    env = {
        "kernel": platform.release(),
        "python": sys.version,
        "os": platform.freedesktop_os_release()["PRETTY_NAME"],
        "exe": sys.executable,
        "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "cpu": command("lscpu"),
        "mem": Path("/proc/meminfo").read_text().splitlines()[:3],
        "load": command("uptime"),
        "redis": command(args.redis, "--version"),
        "compiler": command("gcc", "--version"),
        "git": command("git", "-C", root, "rev-parse", "HEAD"),
        "status": command("git", "-C", root, "status", "--short"),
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
    (out / "environment.json").write_text(json.dumps(env, indent=2))
    with ExitStack() as stack:
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        sock, counter = tmp / "redis.sock", tmp / "counter"

        def spawn(g, *argv):
            # This driver is single-threaded. Bind before Redis can create worker threads.
            p = stack.enter_context(
                sp.Popen(argv, cwd=tmp, preexec_fn=lambda: attach(g))  # noqa: PLW1509
            )
            stack.callback(p.terminate)
            return p

        redis = spawn(
            fg,
            args.redis,
            "--port",
            "0",
            "--unixsocket",
            sock,
            "--save",
            "",
            "--appendonly",
            "no",
            "--loglevel",
            "warning",
            "--maxmemory",
            "512mb",
        )
        preload(sock)
        worker = spawn(bg, args.load, "background", counter)
        results = stack.enter_context((out / "rows.jsonl").open("x"))
        for b, name, rate, burst, i in jobs(args.mode, args.cap, args.blocks):
            trial = uuid.uuid4().hex
            seed = args.seed + 137 * b
            readback = configure(i)

            cmd = (args.load, sock, counter, str(rate), str(burst), str(seed))
            if args.warm:
                command(*cmd, str(args.warm))
            time.sleep(0.05 + random.Random(seed).random() * 0.1)
            pre = capture()
            check_settings(pre, readback)
            before = steal()
            y = json.loads(command(*cmd, str(args.seconds)))
            stolen = steal() - before
            post = capture()
            check_settings(post, readback)
            if (
                worker.poll() is not None
                or redis.poll() is not None
                or pre["observer"] != post["observer"]
            ):
                raise RuntimeError("instance changed")
            row = dict(
                trial=trial,
                block=b,
                workload=name,
                rate=rate,
                burst=burst,
                config=i,
                seed=seed,
                settings=readback,
                steal_ticks=stolen,
                **y,
            )
            for g in (fg, bg):
                old, new = (counters(c, g) for c in (pre, post))
                row[g.name] = {k: v - old[k] for k, v in new.items()}
            row["endpoints"] = [pre["finished_at"], post["started_at"]]
            row["snapshots"] = record_trial(
                pre, post, trial_result(row), root=out / "memory", experiment="redis"
            )
            print(json.dumps(row), file=results, flush=True)
            print(
                b,
                name,
                rate,
                i,
                round(y["p99"], 3),
                round(y["send99"], 3),
                round(y["late"] / y["n"], 4),
                row["redis"]["nr_throttled"],
                flush=True,
            )
            if args.mode == "ladder" and (
                y["late"] > 0.01 * y["n"] or y["elapsed_s"] > args.seconds + 0.1
            ):
                break


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument(
        "mode",
        choices=("ladder", "pilot", "profile", "matrix", "midpoint", "midprofile", "confirm"),
    )
    p.add_argument("output", type=Path)
    p.add_argument("--load", type=Path, required=True)
    p.add_argument("--redis", type=Path, required=True)
    p.add_argument("--cap", type=int, default=200000)
    p.add_argument("--blocks", type=int, default=3)
    p.add_argument("--warm", type=int, default=1)
    p.add_argument("--seconds", type=int, default=2)
    p.add_argument("--seed", type=int, default=117)
    run(p.parse_args())
