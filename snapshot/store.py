"""Atomically publish and verify one round of unclassified parameter observations."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from typing import NamedTuple
from uuid import UUID, uuid4

import model
from . import comparison

VERSION = "3.0.0"
DEFAULT_STORE = Path(__file__).resolve().parent / "runs"
MANIFEST = "manifest.json"
OBSERVATIONS = "observations.jsonl"


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def encode(obj):
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("ascii") + b"\n"


def digest(manifest):
    """Fingerprint the manifest, including the checksum of the observation stream."""
    return hashlib.sha256(encode(manifest)).hexdigest()


def provenance(directory, *, line=None, field=None):
    if line is not None:
        return {"file": str(Path(directory) / OBSERVATIONS), "line": line}
    return {"file": str(Path(directory) / MANIFEST), "field": field}


def counts(context: model.Context):
    rows, skipped = context["records"], context["skipped"]
    failed = sum(r["status"] != "ok" for r in rows)
    return {"records": len(rows), "ok": len(rows) - failed, "failed": failed,
            "skipped": len(skipped), "discovered": len(context["selection"]["discovered_ids"])}


# The JSONL stream contains records. The manifest carries all other Context fields verbatim.
CONTEXT_FIELDS = model.Context.__required_keys__ - {"records"}


def _check_manifest(manifest, sid):
    if not isinstance(manifest, dict):
        raise ValueError("invalid snapshot manifest")
    if manifest.get("snapshot_version") != VERSION:
        raise ValueError("unsupported snapshot version")
    fields = CONTEXT_FIELDS | {"snapshot_version", "snapshot_id", "experiment_id", "collection",
                               "observations_sha256", "counts"}
    if set(manifest) != fields or not isinstance(manifest["collection"], dict):
        raise ValueError("invalid manifest fields")
    if manifest["snapshot_id"] != sid or str(UUID(sid)) != sid:
        raise ValueError(f"archive identity mismatch in {sid}")
    model.check_ids(manifest["experiment_id"])


class Location(NamedTuple):
    offset: int
    length: int
    checksum: bytes


@dataclass(frozen=True)
class Archive:
    directory: Path
    manifest: dict
    context: model.Context
    locations: list[Location]


def _positions(lines):
    offset = 0
    for raw in lines:
        yield Location(offset, len(raw), hashlib.sha256(raw).digest())
        offset += len(raw)


def save(context: model.Context, *, store=DEFAULT_STORE, experiment="manual", collection_info=None):
    archive = publish(context, store=store, experiment=experiment, collection_info=collection_info)
    return archive.directory, archive.manifest


def publish(context: model.Context, *, store=DEFAULT_STORE, experiment="manual", collection_info=None):
    """Verify and publish exactly the supplied Context. Never rediscover or re-read parameters."""
    model.check_context(context)
    rows = context["records"]
    lines = [encode(row) for row in rows]
    payload = b"".join(lines)
    locations = list(_positions(lines))
    manifest = {
        "snapshot_version": VERSION, "snapshot_id": str(uuid4()), "experiment_id": experiment,
        "collection": {"trigger": "manual"} if collection_info is None else collection_info,
        "observations_sha256": hashlib.sha256(payload).hexdigest(), "counts": counts(context),
        **{key: context[key] for key in CONTEXT_FIELDS},
    }
    _check_manifest(manifest, manifest["snapshot_id"])
    store = Path(store).resolve()
    store.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = store / manifest["snapshot_id"]
    with TemporaryDirectory(dir=store, prefix=".capture-") as tmp:
        staged = Path(tmp) / destination.name
        staged.mkdir(mode=0o700)
        for name, data in ((OBSERVATIONS, payload), (MANIFEST, encode(manifest))):
            with (staged / name).open("xb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
        sync_directory(staged)
        staged.rename(destination)
        sync_directory(store)
    return Archive(destination, manifest, context, locations)


def _read_manifest(path, sid):
    meta = path / MANIFEST
    if path.is_symlink() or not path.is_dir() or meta.is_symlink() or not meta.is_file():
        raise ValueError(f"invalid snapshot directory or manifest: {path}")
    manifest = json.loads(meta.read_bytes())
    _check_manifest(manifest, sid)
    return manifest


def file_stamp(directory):
    """Cheap invalidation hint for immutable archives. Not a content digest."""
    path = Path(directory)
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"invalid snapshot directory: {path}")
    parts = []
    for name in (MANIFEST, OBSERVATIONS):
        info = (path / name).lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"invalid snapshot file: {path / name}")
        parts.extend((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return hashlib.sha256(encode(parts)).digest()


def verify_payload(directory, manifest):
    """Check a previously validated payload without decoding it again."""
    with (Path(directory) / OBSERVATIONS).open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != manifest["observations_sha256"]:
            raise ValueError("observations checksum mismatch")


def read_manifest(directory):
    directory = Path(directory)
    manifest = _read_manifest(directory, directory.name)
    data = directory / OBSERVATIONS
    if data.is_symlink() or not data.is_file():
        raise ValueError(f"invalid observation file: {data}")
    return manifest


def _read_context(directory, manifest):
    payload = (directory / OBSERVATIONS).read_bytes()
    if hashlib.sha256(payload).hexdigest() != manifest["observations_sha256"]:
        raise ValueError("observations checksum mismatch")
    lines = payload.splitlines(keepends=True)
    rows = [json.loads(line) for line in lines]
    context = {key: manifest[key] for key in CONTEXT_FIELDS}
    context["records"] = rows
    model.check_context(context)
    if manifest["counts"] != counts(context):
        raise ValueError("manifest disagrees with saved observations")
    return Archive(directory, manifest, context, list(_positions(lines)))


def open_archive(directory) -> Archive:
    path = Path(directory)
    return _read_context(path, read_manifest(path))


def load_context(directory) -> tuple[dict, model.Context]:
    archive = open_archive(directory)
    return archive.manifest, archive.context


def reusable_records(directory, stamp, locations, records):
    """Reuse already read rows only while the archive and each indexed checksum still agree."""
    return (file_stamp(directory) == stamp
            and all(record is not None and hashlib.sha256(encode(record)).digest() == loc.checksum
                    for loc, record in zip(locations, records, strict=True)))


def read_indexed(directory, fingerprint, locations):
    """Authenticate the manifest and only the requested byte ranges, in input order."""
    path = Path(directory)
    manifest = read_manifest(path)
    if digest(manifest) != fingerprint:
        raise ValueError(f"{path.name}: source no longer matches the indexed snapshot")
    if not locations:
        return manifest, []
    result = []
    with (path / OBSERVATIONS).open("rb") as stream:
        for offset, length, checksum in locations:
            if offset < 0 or length <= 0:
                raise ValueError("invalid observation position")
            stream.seek(offset)
            raw = stream.read(length)
            if len(raw) != length or hashlib.sha256(raw).digest() != checksum:
                raise ValueError(f"{path.name}: indexed observation checksum mismatch")
            result.append(json.loads(raw))
    return manifest, result


def compare(before_dir, after_dir, parameter_id=None):
    before, left = load_context(before_dir)
    after, right = load_context(after_dir)
    return comparison.compare(before, after, left["records"], right["records"], parameter_id)


def archive_dirs(root):
    """Ignore unrelated files and private staging areas, never accept a renamed archive."""
    root = Path(root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"not a snapshot archive: {root}")
    for path in sorted(root.iterdir()):
        if path.name.startswith("."):
            continue
        try:
            sid = str(UUID(path.name))
        except ValueError:
            if not path.is_symlink() and (path / MANIFEST).is_file():
                raise ValueError(f"invalid snapshot directory name: {path}")
            continue
        if path.name != sid or path.is_symlink() or not path.is_dir():
            raise ValueError(f"invalid snapshot directory: {path}")
        yield path


def check_removal_files(path):
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"unexpected snapshot directory: {path}")
    allowed = {MANIFEST, OBSERVATIONS}
    for child in path.iterdir():
        if child.name not in allowed or child.is_symlink() or not child.is_file():
            raise ValueError(f"unexpected file in snapshot selected for removal: {child}")


def experiment_archives(root, experiment):
    """Enumerate metadata only. Verify deletion targets before committing a removal."""
    for path in archive_dirs(root):
        manifest = read_manifest(path)
        if manifest["experiment_id"] == experiment:
            yield path, manifest


def verify_removal(directory, fingerprint, *, queued=False):
    path = Path(directory)
    check_removal_files(path)
    manifest = read_manifest(path)
    if digest(manifest) != fingerprint:
        raise ValueError(f"{path.name}: deletion target has changed")
    if queued:
        verify_payload(path, manifest)
    else:
        _read_context(path, manifest)


def remove(directory, snapshot_id, fingerprint):
    """Resume an interrupted removal. Keep the manifest until the data file is gone."""
    source = Path(directory)
    if (not source.is_absolute() or source.name != snapshot_id or str(UUID(snapshot_id)) != snapshot_id
            or source.parent.resolve() != source.parent):
        raise ValueError("invalid queued snapshot path")
    staged = source.with_name("." + snapshot_id + ".memory-delete")
    if source.exists() or source.is_symlink():
        verify_removal(source, fingerprint, queued=True)
        if staged.exists() or staged.is_symlink():
            raise ValueError(f"{snapshot_id}: deletion target has changed")
        source.rename(staged)
    elif staged.exists() or staged.is_symlink():
        check_removal_files(staged)
        if any(staged.iterdir()):
            manifest = _read_manifest(staged, snapshot_id)
            if digest(manifest) != fingerprint:
                raise ValueError(f"{snapshot_id}: staged deletion target has changed")
            if (staged / OBSERVATIONS).exists():
                verify_payload(staged, manifest)
    if staged.exists():
        for name in (OBSERVATIONS, MANIFEST):
            (staged / name).unlink(missing_ok=True)
        staged.rmdir()
    if source.parent.is_dir():
        sync_directory(source.parent)
