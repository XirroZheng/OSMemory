"""Verify or compare snapshot IDs without a live machine or an index."""
import argparse
import json
from pathlib import Path

from . import store


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("verify")
    check.add_argument("snapshot_id")
    compare = commands.add_parser("compare")
    compare.add_argument("before")
    compare.add_argument("after")
    compare.add_argument("--id")
    for cmd in (check, compare):
        cmd.add_argument("--store", type=Path, default=store.DEFAULT_STORE)
    args = parser.parse_args()
    try:
        result = (store.load_context(args.snapshot_id, store=args.store)[0] if args.command == "verify"
                  else store.compare(args.before, args.after, args.id, store=args.store))
        print(json.dumps(result, indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"snapshot: {exc}\n")


if __name__ == "__main__":
    main()
