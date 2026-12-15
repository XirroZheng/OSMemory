"""Command-line orchestration for discovery, one-shot and scheduled reads."""
import argparse
import json
from pathlib import Path
import sys

from collection import Options, SOURCES, engine


def select(parser):
    parser.add_argument("--id", dest="ids", action="append", default=[], help="parameter ID, repeatable")
    parser.add_argument("--source", dest="sources", action="append", default=[], choices=SOURCES)
    parser.add_argument("--discovery", choices=("periodic", "once", "off"))
    parser.add_argument("--include-prefix", action="append", default=[], help="discover IDs under this prefix")
    parser.add_argument("--exclude-prefix", action="append", default=[], help="omit matching discovered IDs")
    parser.add_argument("--host-id")
    parser.add_argument("--cgroup", dest="cgroups", action="append", default=[], help="explicit cgroup v2 path, repeatable")
    parser.add_argument("--active-cgroups", metavar="ROOT", help="discover groups with direct tasks below ROOT")
    parser.add_argument("--cgroup-match", action="append", default=[], help="active group basename glob, repeatable")
    parser.add_argument("--cgroup-depth", type=int, help="maximum scan depth, root is 0 (default 4)")
    parser.add_argument("--cgroup-limit", type=int, help="maximum automatic targets (default 32)")
    parser.add_argument("--cgroup-refresh-every", type=float, help="rescan targets every N seconds (default 30, 0 each tick)")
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
                   cgroups=tuple(args.cgroups), active_cgroups=args.active_cgroups,
                   cgroup_match=tuple(args.cgroup_match), cgroup_depth=args.cgroup_depth,
                   cgroup_limit=args.cgroup_limit, cgroup_refresh_every=args.cgroup_refresh_every,
                   device=args.device, data_path=args.data_path, interface=args.interface,
                   tid=args.tid, labels=labels, node_collectors=tuple(args.node_collector),
                   discovery=args.discovery or "periodic", include_prefixes=tuple(args.include_prefix),
                   exclude_prefixes=tuple(args.exclude_prefix))


def main(argv=None):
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
        cmd.add_argument("--store", type=Path)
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
        if args.command == "watch" or (args.command == "capture" and args.format == "snapshot"):
            return publish(args)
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
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"collection: {exc}\n")


def publish(args):
    """Only persistence commands need the archive, index and scheduling modules."""
    import sqlite3

    from snapshot.store import DEFAULT_STORE
    from .capture import save_and_report

    args.store = args.store or DEFAULT_STORE
    try:
        if args.command == "capture":
            return save_and_report(args)
        from .schedule import configure, watch
        configure(args)
        if args.continuous:
            from .continuous import run
            return run(args)
        if args.min_free_mib is not None:
            raise ValueError("--min-free-mib requires --continuous")
        return watch(args, save_and_report)
    except sqlite3.Error as exc:
        raise ValueError(f"database error: {exc}") from exc
