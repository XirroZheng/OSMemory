"""Coordinate the immutable snapshot archive and its rebuildable Memory index."""
from collections import defaultdict
from datetime import datetime
import sqlite3

import model
from snapshot import comparison
from snapshot import store as snapshots
from . import store
from .retention import retention


def record(context: model.Context, database, *, root=snapshots.DEFAULT_STORE, experiment="manual",
           collection_info=None):
    archive = snapshots.publish(context, store=root, experiment=experiment, collection_info=collection_info)
    path, manifest = archive.directory, archive.manifest
    try:
        store.register(database, archive)
    except (sqlite3.Error, ValueError, OSError) as exc:
        raise ValueError(f"published {path}, indexing failed: {exc}; run memory sync on {path.parent}") from exc
    return path, manifest


def latest_version(database, experiment, host_id):
    """Stream cursor used when resuming a continuous run."""
    with store.connection(database) as db:
        item = next(_version_rows(db, experiment, host_id, latest=True), None)
        return {k: item[k] for k in ("snapshot_id", "finished_at", "boot_id")} if item else None


def versions(database, experiment, host_id, *, at=None):
    """Order retained captures by completion, including late imports, with a deterministic tie break."""
    cutoff = store.utc(at) if at is not None else None
    with store.connection(database) as db:
        items = _version_rows(db, experiment, host_id, cutoff, latest=bool(cutoff))
        results = (_version(row) for row in items)
        return next(results, None) if cutoff else list(results)


def _version_rows(db, experiment, host_id, cutoff=None, *, latest=False):
    model.check_ids(experiment, host_id)
    query = "SELECT * FROM snapshots WHERE experiment_id=? AND host_id=?"
    params = [experiment, host_id]
    if cutoff:
        query += " AND finished_at<=?"
        params.append(cutoff)
    query += " ORDER BY finished_at DESC,snapshot_id DESC LIMIT 1" if latest else " ORDER BY finished_at,snapshot_id"
    return db.execute(query, params)


def _version(row):
    return dict(store.summary(row), snapshot_digest=row["digest"])


def _latest_entries(db, anchors, keys, scope, instance_id, cutoff):
    """Seek the last observation per anchor, parameter and status within its own boot."""
    query = f"""WITH wanted(key) AS (SELECT value FROM json_each(:keys)),
                     states(kind) AS (VALUES ('ok'),('read_error'),('skipped'))
        SELECT a.snapshot_id AS anchor_id, {store.EVENT_COLUMNS}, s.host_id, s.boot_id, s.file_stamp, w.key
        FROM snapshots a CROSS JOIN wanted w CROSS JOIN states st
        JOIN entries e ON e.rowid=(
            SELECT x.rowid FROM entries x JOIN snapshots b ON b.id=x.snapshot_fk
            WHERE x.parameter_id=w.key AND x.scope=:scope AND x.instance_id=:instance
              AND x.status=st.kind AND x.instant<=COALESCE(:cutoff,a.finished_at)
              AND (b.finished_at,b.snapshot_id)<=(a.finished_at,a.snapshot_id)
              AND b.experiment_id=a.experiment_id AND b.host_id=a.host_id AND b.boot_id=a.boot_id
            ORDER BY x.instant DESC,b.snapshot_id DESC,x.line DESC LIMIT 1)
        JOIN snapshots s ON s.id=e.snapshot_fk
        WHERE a.id IN (SELECT value FROM json_each(:anchors))"""
    return db.execute(query, dict(keys=store.encode(keys), scope=scope, instance=instance_id,
                                  cutoff=cutoff, anchors=store.encode([a["id"] for a in anchors])))


def _fields(keys, anchor=None, coverage=None):
    fields = {}
    view = None
    for key in keys:
        status = coverage.get(key) if anchor else "no_snapshot"
        field = {"latest_attempt": None, "last_success": None, "latest_failure_since_success": None}
        if anchor and status not in ("ok", "read_error"):
            if view is None:
                manifest, _ = store.indexed_rows(anchor, [])
                view = comparison.SelectionView(manifest)
            field["selection_at_anchor"] = view.for_key(key)
            status = status or comparison.gap_status(manifest)
        field["coverage_at_anchor"] = status
        fields[key] = field
    return fields


def _contexts(db, anchors, keys, scope, instance_id, *, cutoff=None, frames=None):
    """Resolve one or more anchors together. A frame's last success may predate that frame."""
    entries = store.frame_entries(db, anchors, store.encode(keys), coverage_only=True)
    results = {}
    for anchor in anchors:
        at = cutoff or anchor["finished_at"]
        coverage = store.target_coverage(entries.pop(anchor["id"], ()), scope, instance_id, at)
        results[anchor["snapshot_id"]] = {
            "at": at, "experiment_id": anchor["experiment_id"], "host_id": anchor["host_id"],
            "scope": scope, "instance_id": instance_id, "anchor": _version(anchor),
            "fields": _fields(keys, anchor, coverage)}

    latest = defaultdict(dict)
    for row in _latest_entries(db, anchors, keys, scope, instance_id, cutoff):
        latest[row["anchor_id"], row["key"]][row["status"]] = row
    # Several anchors may refer to the same old observation. Read it only once.
    selected = [row for group in latest.values() for row in store.relevant_entries(group)]
    unique = {(r["snapshot_id"], r["key"]): r for r in selected}
    events = dict(zip(unique, store.events(unique.values(), frames=frames), strict=True))
    for row in selected:
        result = results[row["anchor_id"]]
        field = result["fields"][row["key"]]
        age = datetime.fromisoformat(result["at"]) - datetime.fromisoformat(row["instant"])
        event = dict(events[row["snapshot_id"], row["key"]], snapshot_finished_at=row["finished_at"],
                     age_seconds=age.total_seconds())
        if field["latest_attempt"] is None:
            field["latest_attempt"] = event
        if event["status"] == "ok":
            field["last_success"] = event
        elif event["status"] == "read_error":
            field["latest_failure_since_success"] = event
    return results


def context_at(database, parameter_ids, *, experiment, host_id, scope, instance_id, at, anchor_id=None):
    """Last retained evidence per canonical field for one target in the boot observed at T."""
    cutoff = store.utc(at)
    model.check_ids(scope, instance_id)
    keys = model.parameter_ids(parameter_ids)
    with store.connection(database) as db:
        if anchor_id is None:
            row = next(_version_rows(db, experiment, host_id, cutoff, latest=True), None)
            if row is None:
                return {"at": cutoff, "experiment_id": experiment, "host_id": host_id, "scope": scope,
                        "instance_id": instance_id, "anchor": None, "fields": _fields(keys)}
        else:
            row = store.anchors(db, [anchor_id], experiment, host_id)[anchor_id]
            if row["finished_at"] != cutoff:
                raise ValueError(f"snapshot is unavailable at this point: {anchor_id}")
        return _contexts(db, [row], keys, scope, instance_id, cutoff=cutoff)[row["snapshot_id"]]


def contexts_for_frames(database, frames):
    """Restore the exact completion context of selected frames from one target and selection."""
    frames = list(frames)
    if not frames:
        return {}
    first = frames[0]
    scope, instance = first["scope"], first["instance_id"]
    model.check_ids(scope, instance)
    keys = model.parameter_ids(list(first["fields"]))
    by_id = {frame["snapshot_id"]: frame for frame in frames}
    with store.connection(database) as db:
        anchors = store.anchors(db, by_id, first["experiment_id"], first["host_id"])
        for frame in frames:
            anchor = anchors[frame["snapshot_id"]]
            if (frame["scope"] != scope or frame["instance_id"] != instance
                    or frame["fields"].keys() != first["fields"].keys()
                    or any(frame[k] != anchor[k] for k in ("experiment_id", "host_id", "boot_id", "finished_at"))):
                raise ValueError("inconsistent frame selection or changed archive")
        return _contexts(db, anchors.values(), keys, scope, instance, frames=by_id)


def _evidence(db, snapshot_id, key):
    source = db.execute("SELECT * FROM snapshots WHERE snapshot_id=?", (snapshot_id,)).fetchone()
    if source is None:
        raise ValueError(f"unknown snapshot: {snapshot_id}")
    rows = db.execute("""SELECT * FROM entries WHERE snapshot_fk=? AND parameter_id=?
                         AND line IS NOT NULL ORDER BY line""", (source["id"], key)).fetchall()
    return store.indexed_rows(source, rows)


def changes(database, before, after, parameter_id):
    model.check_ids(before, after, parameter_id)
    with store.connection(database) as db:
        first, left = _evidence(db, before, parameter_id)
        second, right = (first, left) if before == after else _evidence(db, after, parameter_id)
    return comparison.compare(first, second, left, right, parameter_id)
