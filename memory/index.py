"""Disposable segment indexes. No observation values or authoritative state live here."""
import json
import os
import re
import warnings
import zlib

import model
from snapshot import log
from snapshot import store as snapshots
from snapshot.store import utc

BLOCK = 16
VERSION = 2


def trial_reference(info):
    """Index trial links and source filters, never results or configuration values."""
    if info.get("edge") != "post" or "result" not in info:
        return None
    result = info["result"]
    try:
        ref = {"before": info["before"], "workload": result["workload"], "objective": result["objective"]}
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid trial reference") from exc
    model.check_ids(*ref.values())
    return ref


def _summary(archive):
    m = archive.manifest
    fields = ("snapshot_id", "experiment_id", "status", "snapshot_version", "counts")
    row = {**{k: m[k] for k in fields}, **m["observer"], "started_at": utc(m["started_at"]),
           "finished_at": utc(m["finished_at"]), "snapshot_digest": archive.digest,
           "last_observed": max((utc(r["observed_at"]) for r in archive.context["records"]),
                                default=utc(m["finished_at"])),
           "offset": archive.offset, "length": len(archive.frame)}
    if ref := trial_reference(m["collection"]):
        row["trial"] = ref
    return row


def _blocks(archives):
    targets = set()
    frames = []
    for archive in archives:
        frames.append(_summary(archive))
        for row in archive.context["records"]:
            t = row["target"]
            targets.add((row["parameter_id"], t["scope"], t["instance_id"]))
        for skip in archive.context["skipped"]:
            targets.add((skip["parameter_id"], skip["scope"], skip.get("instance_id", "")))
        if len(frames) == BLOCK:
            yield {"frames": frames, "targets": sorted(targets)}
            frames = []
            targets.clear()
    if frames:
        yield {"frames": frames, "targets": sorted(targets)}


def _load(journal, seg):
    try:
        item = json.loads(zlib.decompress(log.checked(journal.path(seg).with_suffix(".idx"))))
        if (item["version"] == VERSION and item["id"] == seg["id"] and item["end"] <= seg["end"]
                and item["count"] <= seg["count"]
                and (item["end"] < seg["end"] or item["chain"] == seg["chain"])):
            return item
    except (FileNotFoundError, ValueError, KeyError, TypeError, zlib.error):
        pass
    return None


def materialize(journal, seg, *, persist=False, rebuild=False):
    """A reader extends a checkpoint in memory only. Rebuild always validates every byte."""
    journal.check(seg)
    item = None if rebuild else _load(journal, seg)
    if item is None:
        item = {"version": VERSION, "id": seg["id"], "count": 0, "end": 0, "chain": "", "blocks": []}
    previous = item["count"]
    if previous == seg["count"]:
        return item["blocks"], previous
    tail = snapshots.scan(journal, seg, offset=item["end"], count=previous, chain=item["chain"])
    item["blocks"].extend(_blocks(tail))
    if persist:
        item.update(count=seg["count"], end=seg["end"], chain=seg["chain"])
        log.atomic(journal.path(seg).with_suffix(".idx"), zlib.compress(log.encode(item), 3))
    return item["blocks"], previous


def checkpoint(journal, seg):
    """An index failure after commit must never cause retry of a durable capture or deletion."""
    try:
        materialize(journal, seg, persist=True)
    except (OSError, ValueError) as exc:
        warnings.warn(f"segment {seg['id']} committed, index checkpoint failed: {exc}", RuntimeWarning)


def maintain(root, *, rebuild=False):
    with log.open_log(root, write=True, create=not rebuild) as journal:
        journal.recover()
        inserted = cached = 0
        for seg in journal.segments:
            _, prior = materialize(journal, seg, persist=True, rebuild=rebuild)
            cached += prior
            inserted += seg["count"] - prior
        cleanup(journal)
        os.fsync(journal.fd)
    return {"inserted": inserted, "already_indexed": cached}


def cleanup(journal):
    live = {s["id"] for s in journal.segments}
    for path in journal.root.glob("*.idx"):
        if re.fullmatch("[0-9a-f]{32}", path.stem) and path.stem not in live:
            path.unlink()


def order(row):
    return row["finished_at"], row["snapshot_id"]


def segments(journal, *, experiment=None, host_id=None, boot_id=None, since=None, until=None):
    filters = experiment, host_id, boot_id
    model.check_ids(*(v for v in filters if v is not None))
    model.time_bounds(since, until)
    start, end = since and utc(since), until and utc(until)
    for seg in journal.segments:
        if (start and seg["high"] < start) or (end and seg["low"] >= end):
            continue
        if all(w is None or w == v for w, v in zip(filters, seg["stream"], strict=True)):
            yield seg


def groups(selected):
    """Only overlapping time ranges need to be sorted together, including late arrivals."""
    group = []
    high = None
    for seg in sorted(selected, key=lambda s: s["low"]):
        if group and seg["low"] > high:
            yield group
            group = []
        high = max(high, seg["high"]) if group else seg["high"]
        group.append(seg)
    if group:
        yield group


def rows(journal, *, selected=None, keys=None, scope=None, instance_id=None, anchors=(), **filters):
    """A block miss can only prune actual evidence. Keep anchors even when all keys are absent."""
    model.check_ids(*(v for v in (scope, instance_id) if v is not None))
    if selected is None:
        selected = segments(journal, **filters)
    for seg in selected:
        blocks, _ = materialize(journal, seg)
        for block in blocks:
            match = keys is None or any(k in keys and (scope is None or scope == s)
                                        and (instance_id is None or instance_id == i)
                                        for k, s, i in block["targets"])
            if not match and not anchors:
                continue
            for row in block["frames"]:
                if not match and row["snapshot_id"] not in anchors:
                    continue
                yield dict(row, segment=seg)


def lookup(journal, ids, **filters):
    wanted = set(ids)
    model.check_ids(*wanted)
    found = {}
    selected = list(segments(journal, **filters))
    for row in rows(journal, selected=reversed(selected)):
        sid = row["snapshot_id"]
        if sid in wanted:
            found[sid] = row
            if len(found) == len(wanted):
                return found
    raise ValueError("snapshot unavailable in the requested stream")


def read(journal, row):
    return snapshots.read_at(journal, row["segment"], row["offset"], row["snapshot_id"], row["snapshot_digest"])
