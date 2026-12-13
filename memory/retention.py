"""Choose archive versions to retain. Snapshot owns all physical archive operations."""
from collections import defaultdict
from contextlib import nullcontext
from pathlib import Path

from snapshot import store as snapshots
from . import store


def _catalog(db, root, experiment):
    indexed = store.archive_index(db, root)
    groups = defaultdict(list)
    for path in snapshots.archive_dirs(root):
        item = indexed.pop(str(path), None)
        if item is not None:
            if item["experiment_id"] != experiment:
                continue
            if snapshots.file_stamp(path) != item["file_stamp"]:
                manifest = snapshots.read_manifest(path)
                if snapshots.digest(manifest) != item["digest"]:
                    raise ValueError(f"indexed archive missing or changed: {path.name}")
                snapshots.verify_payload(path, manifest)
            capture = {k: item[k] for k in ("snapshot_id", "source_dir", "digest", "finished_at",
                                             "host_id", "boot_id")}
            capture["fk"] = item["id"]
        else:
            manifest = snapshots.read_manifest(path)
            if manifest["experiment_id"] != experiment:
                continue
            capture = dict(manifest["observer"], snapshot_id=manifest["snapshot_id"], source_dir=str(path),
                           digest=snapshots.digest(manifest), finished_at=store.utc(manifest["finished_at"]), fk=None)
        groups[capture["host_id"]].append(capture)
    for row in indexed.values():
        if row["experiment_id"] == experiment:
            raise ValueError(f"indexed archive missing or changed: {row['snapshot_id']}")
    return groups


def _unindexed_entries(capture):
    """A standalone archive has no per-instance index. Inspect it only if it can affect the baseline."""
    manifest, context = snapshots.load_context(capture["source_dir"])
    if snapshots.digest(manifest) != capture["digest"]:
        raise ValueError("archive changed during retention planning")
    for line, row in enumerate(context["records"], 1):
        target = row["target"]
        yield dict(snapshot_id=capture["snapshot_id"], parameter_id=row["parameter_id"],
                   scope=target["scope"], instance_id=target["instance_id"], status=row["status"],
                   instant=store.utc(row["observed_at"]), line=line)
    for skip in context["skipped"]:
        if "instance_id" in skip:
            yield dict(skip, snapshot_id=capture["snapshot_id"], instant=capture["finished_at"],
                       status="skipped", line=None)


def _boundary_entries(db, captures, cutoff):
    ids = []
    for capture in captures:
        if capture["fk"] is None:
            yield from _unindexed_entries(capture)
        else:
            ids.append(capture["fk"])
    if ids:
        yield from db.execute("""
            WITH ranked AS (
                SELECT s.snapshot_id,e.parameter_id,e.scope,e.instance_id,e.status,e.instant,e.line,
                       row_number() OVER (
                           PARTITION BY e.parameter_id,e.scope,e.instance_id,e.status
                           ORDER BY e.instant DESC,s.snapshot_id DESC,e.line DESC) AS rank
                FROM entries e JOIN snapshots s ON s.id=e.snapshot_fk
                WHERE e.snapshot_fk IN (SELECT value FROM json_each(?))
                  AND e.instance_id IS NOT NULL AND e.instant<=?
            ) SELECT * FROM ranked WHERE rank=1""", (store.encode(ids), cutoff))


def _baseline(db, captures, cutoff):
    """Preserve the anchor at the boundary and the evidence that context_at would return."""
    completed = [c for c in captures if c["finished_at"] <= cutoff]
    if not completed:
        return set()
    anchor = completed[0]
    protected = {anchor["snapshot_id"]}
    same_boot = [c for c in completed if c["boot_id"] == anchor["boot_id"]]
    if len(same_boot) == 1:
        return protected
    latest = defaultdict(dict)
    for row in _boundary_entries(db, same_boot, cutoff):
        if row["instant"] > cutoff:
            continue
        key = row["parameter_id"], row["scope"], row["instance_id"]
        states = latest[key]
        previous = states.get(row["status"])
        if previous is None or store.entry_order(row) > store.entry_order(previous):
            states[row["status"]] = row
    for states in latest.values():
        protected.update(row["snapshot_id"] for row in store.relevant_entries(states))
    return protected


def _plan(db, root, experiment, cutoff, keep_last):
    candidates, retained = [], []
    for captures in _catalog(db, root, experiment).values():
        captures.sort(key=lambda c: (c["finished_at"], c["snapshot_id"]), reverse=True)
        baseline = set()
        if keep_last and len(captures) > keep_last and captures[-1]["finished_at"] < cutoff:
            baseline = _baseline(db, captures, cutoff)
            # A published round may still await sync. Preserve both visible histories.
            indexed = [c for c in captures if c["fk"] is not None]
            if indexed and len(indexed) != len(captures):
                baseline.update(_baseline(db, indexed, cutoff))
        for i, capture in enumerate(captures):
            del capture["fk"]
            if i < keep_last:
                reason = "latest"
            elif capture["finished_at"] >= cutoff:
                reason = "within_retention"
            elif capture["snapshot_id"] in baseline:
                reason = "boundary_baseline"
            else:
                candidates.append(capture)
                continue
            retained.append(dict(capture, reason=reason))
    return {"experiment_id": experiment, "before": cutoff, "keep_last_per_host": keep_last,
            "candidates": candidates, "retained": retained}


def retention(database, root, experiment, before, *, keep_last=1, apply=False):
    if not experiment.strip() or type(keep_last) is not int or keep_last < 0:
        raise ValueError("retention requires an experiment and a nonnegative keep-last")
    root = Path(root).resolve(strict=True)
    cutoff = store.utc(before)
    if not apply:
        reader = store.connection(database) if Path(database).exists() else nullcontext()
        with reader as db:
            return dict(_plan(db, root, experiment, cutoff, keep_last), applied=False)
    with store.connection(database, write=True) as db:
        plan = _plan(db, root, experiment, cutoff, keep_last)
        store.queue_removals(db, ((c["snapshot_id"], c["source_dir"], c["digest"]) for c in plan["candidates"]))
    # Drain only after the deletion queue is durable. The next write can also recover it.
    with store.connection(database, write=True):
        pass
    return dict(plan, applied=True)
