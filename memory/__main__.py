"""CLI for the OS-Mem observational memory."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from . import MemoryReader, manager, store
from snapshot.store import DEFAULT_STORE


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=store.DEFAULT_DB)
    cmds = parser.add_subparsers(dest="command", required=True)
    add = cmds.add_parser("ingest", help="verify and index one or more snapshot directories")
    add.add_argument("directories", type=Path, nargs="+")
    listing = cmds.add_parser("list", help="list snapshots by completion time")
    show = cmds.add_parser("show", help="read a verified manifest and its original records")
    show.add_argument("snapshot_id")
    history = cmds.add_parser("history", help="read one or more observation series in time order")
    history.add_argument("ids", nargs="+", metavar="PARAMETER")
    for cmd in (listing, history):
        cmd.add_argument("--experiment")
        cmd.add_argument("--since", help="inclusive ISO timestamp with UTC offset")
        cmd.add_argument("--until", help="exclusive ISO timestamp with UTC offset")
    history.add_argument("--scope")
    history.add_argument("--host-id")
    history.add_argument("--boot-id")
    history.add_argument("--instance-id")
    context = cmds.add_parser("context-at", aliases=["context_at"], help="last known evidence for one target at T")
    context.add_argument("ids", nargs="+", metavar="PARAMETER", help="parameter IDs from the captured rows")
    for option in ("experiment", "host-id", "scope", "instance-id", "at"):
        context.add_argument("--" + option, required=True)
    rebuild = cmds.add_parser("rebuild", help="replace this index from a snapshot archive")
    sync = cmds.add_parser("sync", help="index newly published snapshots in an archive")
    versions = cmds.add_parser("versions", help="list retained versions in completion order, or resolve a point in time")
    versions.add_argument("--experiment", required=True)
    versions.add_argument("--host-id", required=True)
    versions.add_argument("--at", help="latest completed capture at or before this timestamp, including UTC offset")
    changes = cmds.add_parser("changes", help="compare one canonical field and its instances across two snapshots")
    changes.add_argument("before")
    changes.add_argument("after")
    changes.add_argument("parameter_id")
    retire = cmds.add_parser("retention", help="preview or apply retention to one experiment in an archive")
    retire.add_argument("--experiment", required=True)
    retire.add_argument("--before", required=True, help="exclusive cutoff based on capture completion")
    retire.add_argument("--keep-last", type=int, default=1, help="keep latest N per host plus boundary evidence, 0 applies a strict cutoff")
    retire.add_argument("--apply", action="store_true", help="apply the policy to the current archive")
    remove = cmds.add_parser("delete-experiment", help="delete one experiment's source snapshots and index rows")
    remove.add_argument("experiment")
    for cmd in (rebuild, remove, sync, retire):
        cmd.add_argument("--store", type=Path, default=DEFAULT_STORE, help="snapshot archive root")
    args = parser.parse_args()
    reader = MemoryReader(args.db)
    try:
        if args.command == "ingest":
            result = store.ingest(args.db, args.directories)
        elif args.command == "show":
            result = reader.get_snapshot(args.snapshot_id)
        elif args.command == "rebuild":
            result = store.rebuild(args.db, args.store)
        elif args.command == "sync":
            result = store.sync(args.db, args.store)
        elif args.command == "versions":
            result = reader.versions(args.experiment, args.host_id, at=args.at)
        elif args.command == "changes":
            result = reader.changes(args.before, args.after, args.parameter_id)
        elif args.command in ("context-at", "context_at"):
            result = reader.context_at(args.ids, experiment=args.experiment, host_id=args.host_id,
                                        scope=args.scope, instance_id=args.instance_id, at=args.at)
        elif args.command == "retention":
            result = manager.retention(args.db, args.store, args.experiment, args.before,
                                       keep_last=args.keep_last, apply=args.apply)
        elif args.command == "delete-experiment":
            result = store.delete_experiment(args.db, args.experiment, args.store)
        else:
            filters = dict(experiment=args.experiment, since=args.since, until=args.until)
            if args.command == "list":
                result = reader.list_snapshots(**filters)
            else:
                result = reader.history(args.ids, scope=args.scope, host_id=args.host_id,
                                       boot_id=args.boot_id, instance_id=args.instance_id, **filters)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
        parser.exit(2, f"memory: {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
