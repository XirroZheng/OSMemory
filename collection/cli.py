"""Command-line orchestration for discovery, one-shot and scheduled reads."""
import argparse
import json
from pathlib import Path
import resource
import sqlite3
import sys
import time

from . import Options, SOURCES, engine


def select(parser):
    parser.add_argument("--id", dest="ids", action="append", default=[], help="parameter ID, repeatable")
    parser.add_argument("--source", dest="sources", action="append", default=[], choices=SOURCES)
    parser.add_argument("--discovery", choices=("periodic", "once", "off"))
    parser.add_argument("--include-prefix", action="append", default=[], help="discover IDs under this prefix")
    parser.add_argument("--exclude-prefix", action="append", default=[], help="omit matching discovered IDs")
    parser.add_argument("--host-id")
    parser.add_argument("--cgroup", type=Path)
    parser.add_argument("--tid", type=int)
    parser.add_argument("--interface")
    disks = parser.add_mutually_exclusive_group()
    disks.add_argument("--device")
    disks.add_argument("--data-path", type=Path, default=Path("/"))
    parser.add_argument("--label", action="append", default=[], help="provider label name=value")
    parser.add_argument("--node-collector", action="append", default=[])


def options(args):
    labels = {}
    for pair in args.label:
        field, sep, value = pair.partition("=")
        if not sep or not field or field in labels:
            raise ValueError("expected unique label names in name=value")
        labels[field] = value
    return Options(ids=tuple(args.ids), sources=tuple(args.sources), host_id=args.host_id,
                   cgroup=args.cgroup, device=args.device, data_path=args.data_path, interface=args.interface,
                   tid=args.tid, labels=labels, node_collectors=tuple(args.node_collector),
                   discovery=args.discovery or "periodic", include_prefixes=tuple(args.include_prefix),
                   exclude_prefixes=tuple(args.exclude_prefix))


def child_cpu_us():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return round((usage.ru_utime + usage.ru_stime) * 1e6)


def capture(args, *, database=None, collection_info=None):
    """One scheduled or manual round. Only this caller knows about CLI options and read plans."""
    if not args.experiment.strip():
        raise ValueError("experiment ID must be nonempty")
    if collection_info is None:
        collection_info = {"trigger": args.trigger, "event_ref": args.event_ref}
    # Account for sampling only. Snapshot publication and indexing are separate work.
    children, cpu, start = child_cpu_us(), time.process_time_ns(), time.perf_counter_ns()
    context = engine.execute(args.options, plan=getattr(args, "plan", None))
    collection_info["elapsed_us"] = (time.perf_counter_ns() - start) // 1000
    collection_info["process_cpu_us"] = (time.process_time_ns() - cpu) // 1000
    collection_info["children_cpu_us"] = child_cpu_us() - children
    metadata = dict(experiment=args.experiment, collection_info=collection_info)
    if database is None:
        from snapshot.store import save
        return save(context, store=args.store, **metadata)
    from memory.manager import record
    return record(context, database, root=args.store, **metadata)


def save_and_report(args, *, collection_info=None):
    path, manifest = capture(args, database=args.memory_db, collection_info=collection_info)
    print(path, flush=True)
    print(manifest["status"], manifest["counts"], file=sys.stderr)
    for group, error in manifest["issues"].items():
        print(group, error, file=sys.stderr)
    return int(manifest["status"] == "partial")


def main(argv=None):
    from snapshot.store import DEFAULT_STORE
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    scan = commands.add_parser("discover", aliases=["catalog"], help="list current parameter IDs and read interfaces")
    read = commands.add_parser("read", help="read to stdout without saving data")
    once = commands.add_parser("capture", help="publish one snapshot")
    timed = commands.add_parser("watch", help="schedule repeated snapshots")
    for cmd in (scan, read, once, timed):
        select(cmd)
    for cmd in (once, timed):
        cmd.add_argument("--experiment", default="manual")
        cmd.add_argument("--store", type=Path, default=DEFAULT_STORE)
        cmd.add_argument("--memory-db", type=Path)
    once.add_argument("--format", choices=("snapshot","jsonl"), default="snapshot")
    once.add_argument("--trigger", default="manual")
    once.add_argument("--event-ref")
    mode = timed.add_mutually_exclusive_group(required=True)
    mode.add_argument("--rounds", type=int)
    mode.add_argument("--continuous", action="store_true")
    timed.add_argument("--config", type=Path, help="TOML sampling groups, sources and discovery policy")
    timed.add_argument("--all", action="store_true", help="explicitly allow unscoped sampling")
    timed.add_argument("--fast-every", type=float, help="default period in seconds (30)")
    timed.add_argument("--slow-every", type=float, help="slow period in seconds (300)")
    timed.add_argument("--refresh-every", type=float,
                       help="refresh discovery metadata every N seconds (0 = every round)")
    timed.add_argument("--min-free-mib", type=int)
    timed.add_argument("--fast-id", action="append", default=[])
    timed.add_argument("--slow-id", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        args.options = options(args)
        if args.command in ("discover", "catalog"):
            result = engine.execute(args.options, describe=True)
            print(json.dumps(result, sort_keys=True, indent=2))
            return int(bool(result["missing"] or result["issues"]))
        if args.command == "watch":
            from .schedule import configure, watch
            configure(args)
            if args.continuous:
                from .continuous import run
                return run(args)
            if args.min_free_mib is not None:
                parser.error("--min-free-mib requires --continuous")
            return watch(args, save_and_report)
        if args.command == "capture" and args.format == "snapshot":
            return save_and_report(args)
        if getattr(args, "memory_db", None):
            parser.error("--memory-db requires a snapshot")
        result = engine.execute(args.options)
        for record in result["records"]:
            print(json.dumps(record, allow_nan=False))
        for skip in result["skipped"]:
            print(json.dumps(skip), file=sys.stderr)
        if result["issues"]:
            print(json.dumps(result["issues"]), file=sys.stderr)
        return int(result["status"] == "partial")
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
        parser.exit(2, f"collection: {exc}\n")
