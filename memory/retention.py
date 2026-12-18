"""Plan logical retention. Only Snapshot rewrites committed storage."""
from collections import defaultdict
from datetime import timedelta

import model
from snapshot import log
from snapshot import store as snapshots

from . import index, store


def _baseline(journal, rows, cutoff):
    completed = [r for r in rows if r["finished_at"] <= cutoff]
    if not completed:
        return set()
    anchor = completed[0]
    protected = {anchor["snapshot_id"]}
    # Rows are newest first. Keep each boot's earliest retained anchor, even on ties.
    first = {r["boot_id"]: index.order(r) for r in rows if r["finished_at"] >= cutoff}
    first.setdefault(anchor["boot_id"], index.order(anchor))
    latest = defaultdict(dict)
    for row in completed:
        # History uses observation time, even when a frame completed before the cutoff.
        if row["last_observed"] >= cutoff:
            protected.add(row["snapshot_id"])
        limit = first.get(row["boot_id"])
        if limit is None or index.order(row) > limit:
            continue
        for entry in store.entries(index.read(journal, row)):
            if entry.instance is None or entry.instant > cutoff:
                continue
            states = latest[row["boot_id"], entry.key, entry.scope, entry.instance]
            if entry.status not in states or entry.order > states[entry.status].order:
                states[entry.status] = entry
    for states in latest.values():
        protected.update(entry.sid for entry in store.relevant(states.values()))
    return protected


def _budget_cutoff(rows, limit):
    """Keep the newest whole timestamp groups that fit. Boundary protection takes priority."""
    sizes = defaultdict(int)
    for row in rows:
        sizes[row["finished_at"]] += row["length"]
    for stamp in sorted(sizes, reverse=True):
        limit -= sizes[stamp]
        if limit < 0:
            return (model.timestamp(stamp) + timedelta(microseconds=1)).isoformat(timespec="microseconds")
    return min(sizes, default=None)


def _plan(journal, experiment, cutoff, keep_last, protect, max_bytes):
    groups = defaultdict(list)
    for row in index.rows(journal, experiment=experiment):
        groups[row["host_id"]].append(row)
    if max_bytes is not None:
        cutoff = _budget_cutoff((r for rows in groups.values() for r in rows), max_bytes)
    candidates, retained = [], []
    unknown = set(protect)
    for rows in groups.values():
        rows.sort(key=index.order, reverse=True)
        baseline = set()
        if keep_last and len(rows) > keep_last and rows[-1]["finished_at"] < cutoff:
            baseline = _baseline(journal, rows, cutoff)
        # A valid result always finishes after its start on this host.
        starts = set()
        for i, row in enumerate(rows):
            sid = row["snapshot_id"]
            item = {k: row[k] for k in ("snapshot_id", "host_id", "boot_id", "finished_at", "length")}
            unknown.discard(sid)
            if sid in protect:
                reason = "protected"
            elif i < keep_last:
                reason = "latest"
            elif row["finished_at"] >= cutoff:
                reason = "within_retention"
            elif sid in baseline:
                reason = "boundary_baseline"
            elif sid in starts:
                reason = "trial_start"
            else:
                candidates.append(item)
                continue
            retained.append(dict(item, reason=reason))
            starts.discard(sid)
            if "trial" in row:
                starts.add(row["trial"]["before"])
        if starts:
            raise ValueError("missing or mismatched trial endpoint")
    if unknown:
        raise ValueError("protected snapshot unavailable in this experiment")
    return {"experiment_id": experiment, "before": cutoff, "keep_last_per_host": keep_last,
            "candidates": candidates, "retained": retained, "max_bytes": max_bytes,
            "candidate_bytes": sum(c["length"] for c in candidates),
            "retained_bytes": sum(c["length"] for c in retained)}


def _retained(journal, seg, remove):
    for archive in snapshots.scan(journal, seg):
        if archive.manifest["snapshot_id"] not in remove:
            yield archive.frame


def _remove(journal, experiment, remove):
    # Verify candidates and protected evidence before swapping any references.
    replacements = {}
    found = set()
    for seg in journal.segments:
        if seg["stream"][0] != experiment:
            continue
        ids = {a.manifest["snapshot_id"] for a in snapshots.scan(journal, seg)}
        if ids & remove:
            replacements[seg["id"]] = None if ids <= remove else _retained(journal, seg, remove)
            found.update(ids & remove)
    if found != remove:
        raise ValueError("retention plan disagrees with committed snapshots")
    previous = {seg["id"] for seg in journal.segments}
    journal.rewrite(replacements)
    for seg in journal.segments:
        if seg["id"] not in previous:
            index.checkpoint(journal, seg)
    index.cleanup(journal)


def retention(root, experiment, before=None, *, keep_last=1, protect=(), max_bytes=None, apply=False):
    model.check_ids(experiment)
    if type(keep_last) is not int or keep_last < 0:
        raise ValueError("retention requires a nonnegative keep-last")
    if (before is None) == (max_bytes is None):
        raise ValueError("provide exactly one retention cutoff or byte budget")
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise ValueError("retention requires a nonnegative byte budget")
    protected = set(model.parameter_ids(protect, allow_empty=True))
    with log.open_log(root, write=apply) as journal:
        cutoff = index.utc(before) if before is not None else None
        plan = _plan(journal, experiment, cutoff, keep_last, protected, max_bytes)
        if apply:
            _remove(journal, experiment, {c["snapshot_id"] for c in plan["candidates"]})
        return dict(plan, applied=apply)


def delete_experiment(root, experiment):
    model.check_ids(experiment)
    with log.open_log(root, write=True) as journal:
        ids = {r["snapshot_id"] for r in index.rows(journal, experiment=experiment)}
        _remove(journal, experiment, ids)
    return {"experiment_id": experiment, "deleted_snapshots": len(ids)}
