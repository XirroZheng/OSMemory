"""Collect a real trace inside a disposable, delegated systemd user service."""
import math
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import select
import subprocess
import sys
import time
from uuid import uuid4

import collection
from model import Context


LEVELS = {
    "linux.cgroup.cpu.max": ("200000 100000", "50000 100000"),
    "linux.cgroup.memory.high": ("134217728", "67108864"),
}
STATS = "linux.cgroup.cpu.stat"
_REQUIREMENTS = ("live capture requires a regular user with a running systemd --user, "
                 "DelegateSubgroup support and delegated cgroup v2 cpu and memory controllers")

# Only this process runs under the limits. EOF ends the transient service even
# if the controller exits unexpectedly. Each pulse has a wall-time deadline.
_WORKER = """
import sys, time
with open('/proc/self/cgroup') as f:
    print(next(line[3:].strip() for line in f if line.startswith('0::')), flush=True)
for line in sys.stdin:
    deadline = time.monotonic() + float(line)
    start = time.process_time_ns()
    while time.monotonic() < deadline:
        pass
    print(time.process_time_ns() - start, flush=True)
"""


def _reply(proc):
    if not select.select([proc.stdout], [], [], 10)[0]:
        raise RuntimeError("live worker did not respond within 10 seconds")
    reply = proc.stdout.readline().strip()
    if not reply:
        raise RuntimeError(f"live worker exited early. {_REQUIREMENTS}")
    return reply


@contextmanager
def _service(timeout):
    unit = f"osmemory-{uuid4().hex}.service"
    cmd = ["systemd-run", "--user", "--quiet", "--pipe", "--wait", "--collect",
           "--service-type=exec", "--unit", unit, "-p", f"RuntimeMaxSec={timeout}",
           "-p", "Delegate=cpu memory", "-p", "DelegateSubgroup=sample",
           sys.executable, "-I", "-B", "-c", _WORKER]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        try:
            member = Path(_reply(proc))
            if (not member.is_absolute() or ".." in member.parts
                    or member.parts[-2:] != (unit, "sample")):
                raise RuntimeError(f"unrecognized worker cgroup. {_REQUIREMENTS}")
            group = Path("/sys/fs/cgroup") / member.relative_to("/")
            # Restrict all controller writes to this new unit and its child.
            (group.parent / "cgroup.subtree_control").write_text("+cpu +memory")
            yield proc, group
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()  # systemd still enforces the worker's runtime limit.
        if proc.returncode:
            raise RuntimeError(f"live worker exited with status {proc.returncode}")


def _utc():
    return datetime.now(timezone.utc).isoformat()


def capture(parameter_id: str, limited: list[bool], busy: list[bool],
            interval: float) -> tuple[list[Context], list[dict]]:
    """Return unmodified L2 observations and a separate, private controller log."""
    if (parameter_id not in LEVELS or not limited or len(limited) != len(busy)
            or any(type(x) is not bool for plan in (limited, busy) for x in plan)
            or not 0.01 <= interval <= 10):
        raise ValueError("expected a supported parameter, equal nonempty boolean plans "
                         "and a sampling interval of 0.01 to 10 seconds")
    if os.geteuid() == 0:
        raise RuntimeError(_REQUIREMENTS)
    contexts, events = [], []
    timeout = math.ceil(20 + len(limited) * (interval + 0.2))
    try:
        with _service(timeout) as (proc, group):
            path = group / parameter_id.removeprefix("linux.cgroup.")
            sample = collection.prepare(parameter_id, STATS, sources=("cgroup",), cgroup=group)
            for i, (low, load) in enumerate(zip(limited, busy)):
                start = time.monotonic()
                value = LEVELS[parameter_id][int(low)]
                write = i == 0 or low != limited[i - 1]
                event = dict(index=i, parameter_id=parameter_id, started_at=_utc(),
                             operation="write" if write else "hold", requested=value, busy=load)
                if write:
                    path.write_text(value)
                event["readback"] = path.read_text().strip()
                event["verified_at"] = _utc()
                if event["readback"] != value:
                    raise RuntimeError(f"round {i}: controller readback mismatch")
                pulse = min(0.1, 0.8 * interval) if load else 0
                print(pulse, file=proc.stdin, flush=True)
                event["worker_cpu_ns"] = int(_reply(proc))
                event["pulse_seconds"] = pulse
                time.sleep(max(0, interval - (time.monotonic() - start)))
                ctx = sample()
                rows = {r["parameter_id"]: r for r in ctx["records"]}
                if (ctx["status"] != "complete" or len(ctx["records"]) != 2
                        or rows.keys() != {parameter_id, STATS}
                        or rows[parameter_id]["value"] != value
                        or rows[parameter_id]["target"] != rows[STATS]["target"]
                        or (i and rows[parameter_id]["target"] != contexts[0]["records"][0]["target"])):
                    raise RuntimeError(f"round {i}: incomplete or inconsistent L2 observation")
                event["finished_at"] = _utc()
                events.append(event)
                contexts.append(ctx)
    except OSError as exc:
        raise RuntimeError(f"{_REQUIREMENTS}. {exc}") from exc
    return contexts, events
