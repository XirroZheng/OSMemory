"""Continuous managed polling for Linux. The user service supervises process restarts."""
from collections import Counter
from contextlib import ExitStack
import fcntl
import hashlib
from pathlib import Path
import shutil
import signal
import sqlite3
import sys
from threading import Event
import time

from memory import manager, store
from . import engine, schedule
from .cli import capture


def run(args):
    reserve = 1024 if args.min_free_mib is None else args.min_free_mib
    if reserve < 0 or not args.experiment.strip():
        raise ValueError("continuous watch requires a nonnegative disk reserve and a nonempty experiment")
    archive = args.store.resolve()
    database = Path(args.memory_db or store.DEFAULT_DB).resolve()
    archive.mkdir(parents=True, exist_ok=True)
    database.parent.mkdir(parents=True, exist_ok=True)
    lock_name = hashlib.sha256(args.experiment.encode()).hexdigest()
    stopped = Event()
    with ExitStack() as stack:
        lock = stack.enter_context((archive / (".watch-" + lock_name + ".lock")).open("a"))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"continuous watch is already running for {args.experiment} in {archive}") from exc
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(sig, lambda *_: stopped.set())
            stack.callback(signal.signal, sig, previous)
        host = engine.observer_identity(args.options.host_id)["host_id"]
        omitted = Counter()
        first = True
        normal_health = {}

        def publish(args, *, collection_info):
            nonlocal first
            if any(shutil.disk_usage(path).free < reserve * 1024**2 for path in (archive, database.parent)):
                if not omitted:
                    print(f"watch paused: less than {reserve} MiB free", file=sys.stderr, flush=True)
                omitted.update(collection_info["due_groups"])
                omitted.update(collection_info["missed_ticks"])
                return None  # No capture attempted. Keep startup groups pending.
            if first:
                # Recover any file published just before a previous process exited.
                store.sync(database, archive)
                collection_info["previous_snapshot"] = manager.latest_version(database, args.experiment, host)
            collection_info["continuous"] = True
            if omitted:
                collection_info["omitted_low_space"] = dict(omitted)
                print(f"watch resumed after low disk space: {dict(omitted)}", file=sys.stderr, flush=True)
            path, manifest = capture(args, database=database, collection_info=collection_info)
            counts = manifest["counts"]
            health = (manifest["status"], counts["failed"], counts["skipped"])
            group = tuple(collection_info["due_groups"])
            if first or normal_health.get(group) != health or omitted:
                print(f"watch {args.experiment} {group}: {health[0]}, {counts['ok']}/{counts['records']} ok, "
                      f"{counts['skipped']} skipped, {path}",
                      file=sys.stderr, flush=True)
            normal_health[group] = health
            omitted.clear()
            first = False
            return int(health[0] == "partial")

        try:
            schedule.watch(args, publish, clock=lambda: time.clock_gettime_ns(time.CLOCK_BOOTTIME),
                           sleep=stopped.wait, stopped=stopped.is_set)
        except sqlite3.Error as exc:
            raise ValueError(f"continuous watch database error: {exc}") from exc
        return 0
