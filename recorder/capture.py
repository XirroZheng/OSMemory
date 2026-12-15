"""Measure one L2 read, then hand its unchanged Context to L3."""
import resource
import sys
import time

from collection import engine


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
