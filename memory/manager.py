"""Record complete rounds and reconstruct evidence at exact completion boundaries."""
import heapq
from collections import defaultdict
from datetime import datetime

import model
from snapshot import comparison, log
from snapshot import store as snapshots

from . import index, store
from .retention import retention

__all__ = ("changes", "context_at", "contexts_for_frames", "latest_version", "record", "retention", "versions")


def record(context: model.Context, *, root=snapshots.DEFAULT_STORE, experiment="manual", collection_info=None):
    prepared = snapshots.prepare(context, experiment, collection_info)
    with log.open_log(root, write=True, create=True) as journal:
        return _publish(journal, prepared)


def _publish(journal, prepared):
    manifest = prepared[0]
    seg, sealed = snapshots.publish(journal, prepared)
    if sealed:
        index.checkpoint(journal, sealed)
    if seg["count"] % index.BLOCK == 0:
        index.checkpoint(journal, seg)
    return manifest["snapshot_id"], manifest


def _version(row):
    return dict(store.summary(row), snapshot_digest=row["snapshot_digest"])


def _latest(journal, experiment, host_id, cutoff=None, *, boot_id=None):
    model.check_ids(experiment, host_id)
    segments = index.segments(journal, experiment=experiment, host_id=host_id, boot_id=boot_id)
    for group in reversed(list(index.groups(segments))):
        if cutoff is not None and group[0]["low"] > cutoff:
            continue
        rows = index.rows(journal, selected=group)
        latest = max((r for r in rows if cutoff is None or r["finished_at"] <= cutoff), key=index.order, default=None)
        if latest:
            return latest
    return None


def latest_version(root, experiment, host_id):
    with log.open_log(root) as journal:
        row = _latest(journal, experiment, host_id)
        return {k: row[k] for k in ("snapshot_id", "finished_at", "boot_id")} if row else None


def versions(root, experiment, host_id, *, at=None):
    model.check_ids(experiment, host_id)
    with log.open_log(root) as journal:
        if at is not None:
            row = _latest(journal, experiment, host_id, index.utc(at))
            return _version(row) if row else None
        rows = index.rows(journal, experiment=experiment, host_id=host_id)
        return [_version(row) for row in sorted(rows, key=index.order)]


def _result(experiment, host, scope, instance, at, keys, anchor=None, latest=None):
    fields = {}
    for key in keys:
        field = {"latest_attempt": None, "last_success": None, "latest_failure_since_success": None,
                 "coverage_at_anchor": "no_snapshot"}
        fields[key] = field
        if anchor is None:
            continue
        status = anchor.target(key, scope, instance, at)["status"]
        field["coverage_at_anchor"] = status
        if status not in ("ok", "read_error"):
            field["selection_at_anchor"] = anchor.selection(key)
        states = latest[key]
        for entry in store.relevant(pair[0] for pair in states.values()):
            age = datetime.fromisoformat(at) - datetime.fromisoformat(entry.instant)
            event = dict(states[entry.status][1], age_seconds=age.total_seconds())
            if field["latest_attempt"] is None:
                field["latest_attempt"] = event
            if entry.status == "ok":
                field["last_success"] = event
            elif entry.status == "read_error":
                field["latest_failure_since_success"] = event
    return {"at": at, "experiment_id": experiment, "host_id": host, "scope": scope,
            "instance_id": instance, "anchor": _version(anchor.row) if anchor else None,
            "fields": fields}


def _timeline(journal, stream, anchors, wanted, scope, instance, *, reverse):
    """A single anchor can stop once even the newest possible earlier value is too old."""
    experiment, host, boot = stream
    ceiling = max(map(index.order, anchors.values()))
    selected = index.segments(journal, experiment=experiment, host_id=host, boot_id=boot)
    groups = index.groups(s for s in selected if s["low"] <= ceiling[0])
    for group in reversed(list(groups)) if reverse else groups:
        rows = index.rows(journal, selected=group, keys=wanted, scope=scope, instance_id=instance,
                          anchors=anchors)
        ordered = sorted((r for r in rows if index.order(r) <= ceiling), key=index.order)
        if not reverse:
            for row in ordered:
                yield row, None
            continue
        # Use observation time as well as completion time. Late timestamps are legal.
        upper = (group[0]["low"], "")
        bounds = []
        for row in ordered:
            bounds.append(upper)
            upper = max(upper, (max(row["last_observed"], row["finished_at"]), row["snapshot_id"]))
        for row, bound in zip(reversed(ordered), reversed(bounds), strict=True):
            yield row, bound


def _contexts(journal, anchors, keys, scope, instance, *, cutoff=None):
    """Sweep once per boot. Future-dated samples wait for their own observation time."""
    results = {}
    groups = defaultdict(dict)
    for sid, row in anchors.items():
        groups[row["experiment_id"], row["host_id"], row["boot_id"]][sid] = row
    wanted = set(keys)
    for stream, group in groups.items():
        experiment, host, _ = stream
        latest = defaultdict(dict)
        pending = []
        single = len(group) == 1
        anchor = None
        if single:
            at = cutoff or next(iter(group.values()))["finished_at"]
        for row, bound in _timeline(journal, stream, group, wanted, scope, instance, reverse=single):
            if not single:
                at = row["finished_at"]
            current = store.Round(journal, row, wanted)
            for key, entries in current.by_key.items():
                for entry in entries:
                    if entry.scope == scope and entry.instance == instance:
                        event = current.event(key, entry)
                        event["snapshot_finished_at"] = row["finished_at"]
                        heapq.heappush(pending, (entry.order, key, entry, event))
            while pending and pending[0][0][0] <= at:
                _, key, entry, event = heapq.heappop(pending)
                states = latest[key]
                if entry.status not in states or entry.order > states[entry.status][0].order:
                    states[entry.status] = entry, event
            sid = row["snapshot_id"]
            if single:
                if sid in group:
                    anchor = current
                if all("ok" in latest[k] and latest[k]["ok"][0].order[:2] > bound for k in keys):
                    break
            elif sid in group:
                results[sid] = _result(experiment, host, scope, instance, at, keys, current, latest)
        if single:
            results[anchor.row["snapshot_id"]] = _result(experiment, host, scope, instance, at, keys, anchor, latest)
    return results


def context_at(root, parameter_ids, *, experiment, host_id, scope, instance_id, at, anchor_id=None, boot_id=None):
    cutoff = index.utc(at)
    model.check_ids(experiment, host_id, scope, instance_id)
    keys = model.parameter_ids(parameter_ids)
    with log.open_log(root) as journal:
        if anchor_id is None:
            row = _latest(journal, experiment, host_id, cutoff, boot_id=boot_id)
            if row is None:
                return _result(experiment, host_id, scope, instance_id, cutoff, keys)
            anchor_id = row["snapshot_id"]
        else:
            row = index.lookup(journal, [anchor_id], experiment=experiment, host_id=host_id, boot_id=boot_id)[anchor_id]
            if row["finished_at"] != cutoff:
                raise ValueError(f"snapshot is unavailable at this point: {anchor_id}")
        return _contexts(journal, {anchor_id: row}, keys, scope, instance_id, cutoff=cutoff)[anchor_id]


def contexts_for_frames(root, frames):
    frames = list(frames)
    if not frames:
        return {}
    first = frames[0]
    scope, instance = first["scope"], first["instance_id"]
    model.check_ids(scope, instance, first["experiment_id"], first["host_id"])
    keys = model.parameter_ids(list(first["fields"]))
    with log.open_log(root) as journal:
        anchors = index.lookup(journal, [f["snapshot_id"] for f in frames],
                               experiment=first["experiment_id"], host_id=first["host_id"])
        for frame in frames:
            anchor = anchors[frame["snapshot_id"]]
            if (frame["scope"] != scope or frame["instance_id"] != instance
                    or frame["fields"].keys() != first["fields"].keys()
                    or any(frame[k] != anchor[k] for k in ("experiment_id", "host_id", "boot_id", "finished_at"))):
                raise ValueError("inconsistent frame selection or changed archive")
        return _contexts(journal, anchors, keys, scope, instance)


def changes(root, before, after, parameter_id):
    model.check_ids(before, after, parameter_id)
    with log.open_log(root) as journal:
        sources = index.lookup(journal, [before, after])
        a = index.read(journal, sources[before])
        b = a if before == after else index.read(journal, sources[after])
    return comparison.compare(a.manifest, b.manifest, a.context["records"], b.context["records"], parameter_id)
