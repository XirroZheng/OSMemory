"""One Context per self-contained frame. No discovery, cross-round state or indexes."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import timezone
import json
from pathlib import Path
from uuid import uuid4

import model
from . import comparison, log

VERSION = "4.0.0"
DEFAULT_STORE = Path(__file__).resolve().parent / "runs"
CONTEXT_FIELDS = model.Context.__required_keys__ - {"records"}
FIELDS = CONTEXT_FIELDS | {"snapshot_version", "snapshot_id", "experiment_id", "collection", "counts"}


def counts(context):
    rows = context["records"]
    failed = sum(r["status"] != "ok" for r in rows)
    return {"records": len(rows), "ok": len(rows) - failed, "failed": failed,
            "skipped": len(context["skipped"]), "discovered": len(context["selection"]["discovered_ids"])}


def _check_targets(context):
    selection = context["selection"]
    selectors = selection["selectors"]
    if "cgroup_targets" not in selectors:
        return
    targets = selectors["cgroup_targets"]
    if not isinstance(targets, list) or not all(isinstance(t, dict) for t in targets):
        raise ValueError("invalid cgroup targets")
    identities = [t.get("instance_id") for t in targets]
    model.check_ids(*identities)
    expected = set(identities)
    if len(expected) != len(identities):
        raise ValueError("duplicate cgroup target")
    observed = defaultdict(set)
    for row in context["records"]:
        key = row["parameter_id"]
        if key.startswith("linux.cgroup."):
            target = row["target"]
            if target["scope"] != "cgroup" or target["instance_id"] not in expected:
                raise ValueError("observation outside selected cgroups")
            observed[key].add(target["instance_id"])
    # Expanded prefixes don't distinguish explicit keys from heterogeneous discovered fields.
    if not selectors.get("include_prefixes"):
        for key in observed.keys() & selection["resolved_ids"].keys():
            if observed[key] != expected:
                raise ValueError(f"incomplete cgroup target coverage: {key}")


def utc(text):
    return model.timestamp(text).astimezone(timezone.utc).isoformat(timespec="microseconds")


def stream_id(manifest):
    return [manifest["experiment_id"], manifest["observer"]["host_id"], manifest["observer"]["boot_id"]]


def _validate(sid, manifest, records):
    if not isinstance(manifest, dict) or manifest.keys() != FIELDS or not isinstance(manifest["collection"], dict):
        raise ValueError("invalid snapshot manifest")
    if manifest["snapshot_version"] != VERSION:
        raise ValueError("unsupported snapshot version")
    if manifest["snapshot_id"] != sid:
        raise ValueError("archive identity mismatch")
    model.check_ids(manifest["experiment_id"])
    context = {key: manifest[key] for key in CONTEXT_FIELDS}
    context["records"] = records
    model.check_context(context)
    _check_targets(context)
    if manifest["counts"] != counts(context):
        raise ValueError("manifest disagrees with saved observations")
    return context


def prepare(context, experiment, collection_info):
    model.check_context(context)
    _check_targets(context)
    model.check_ids(experiment)
    if collection_info is not None and not isinstance(collection_info, dict):
        raise ValueError("invalid collection metadata")
    sid = str(uuid4())
    manifest = {"snapshot_version": VERSION, "snapshot_id": sid, "experiment_id": experiment,
                "collection": {"trigger": "manual"} if collection_info is None else collection_info,
                "counts": counts(context), **{key: context[key] for key in CONTEXT_FIELDS}}
    data = [manifest, context["records"]]
    payload = log.encode(data)
    if json.loads(payload) != data:
        raise ValueError("snapshot must round-trip through JSON without loss")
    instants = {r["observed_at"] for r in context["records"]}
    instants.add(context["finished_at"])
    times = [utc(t) for t in instants]
    return manifest, log.pack(sid, payload), min(times), max(times)


def publish(journal, prepared):
    manifest, frame, low, high = prepared
    return journal.append(stream_id(manifest), frame, low, high)


def save(context: model.Context, *, store=DEFAULT_STORE, experiment="manual", collection_info=None):
    prepared = prepare(context, experiment, collection_info)
    with log.open_log(store, write=True, create=True) as journal:
        publish(journal, prepared)
    manifest = prepared[0]
    return manifest["snapshot_id"], manifest


@dataclass(frozen=True)
class Archive:
    manifest: dict
    context: model.Context
    offset: int
    frame: bytes

    @property
    def digest(self):
        return log.TRAILER.unpack_from(self.frame, -log.TRAILER.size)[0].hex()


def _read(fp, seg):
    offset = fp.tell()
    sid, payload, frame = log.read_frame(fp, seg["end"])
    manifest, records = json.loads(payload)
    context = _validate(sid, manifest, records)
    if stream_id(manifest) != seg["stream"]:
        raise ValueError("snapshot stream mismatch")
    return Archive(manifest, context, offset, frame)


def read_at(journal, seg, offset, sid, digest):
    journal.check(seg)
    with journal.path(seg).open("rb") as fp:
        fp.seek(offset)
        archive = _read(fp, seg)
    if archive.manifest["snapshot_id"] != sid or archive.digest != digest:
        raise ValueError("snapshot and index disagree")
    return archive


def scan(journal, seg, *, offset=0, count=0, chain=""):
    """Validate a segment or extend an authenticated prefix, including frame order."""
    journal.check(seg)
    with journal.path(seg).open("rb") as fp:
        fp.seek(offset)
        while fp.tell() < seg["end"]:
            archive = _read(fp, seg)
            chain = log.chain(chain, archive.frame)
            count += 1
            yield archive
        if fp.tell() != seg["end"] or count != seg["count"] or chain != seg["chain"]:
            raise ValueError("segment count or checksum mismatch")


def load_context(snapshot_id, *, store=DEFAULT_STORE):
    """Index-independent read for recovery and inspection."""
    model.check_ids(snapshot_id)
    with log.open_log(store) as journal:
        for seg in reversed(journal.segments):
            journal.check(seg)
            with journal.path(seg).open("rb") as fp:
                offset = log.find_offset(fp, seg["end"], snapshot_id)
                if offset is not None:
                    fp.seek(offset)
                    archive = _read(fp, seg)
                    return archive.manifest, archive.context
    raise ValueError(f"unknown snapshot: {snapshot_id}")


def compare(before, after, parameter_id=None, *, store=DEFAULT_STORE):
    a, left = load_context(before, store=store)
    b, right = load_context(after, store=store)
    return comparison.compare(a, b, left["records"], right["records"], parameter_id)
