"""Local append-only segments. Only the atomic catalog makes bytes visible."""
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import struct
from tempfile import mkstemp
import time
from uuid import UUID, uuid4
import zlib


CATALOG = "catalog"
MIRROR = "catalog.copy"
MAX_BYTES = 32 << 20
MAX_FRAMES = 512
MAX_SECONDS = 3600
# Magic includes the codec/version. The digest covers the header and compressed payload.
HEADER = struct.Struct(">4s16sQQ")
TRAILER = struct.Struct(">32sQ4s")
MAGIC = b"OSM1"
END = b"END1"


def encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("ascii")


def pack(snapshot_id, payload):
    compressed = zlib.compress(payload, level=3)
    body = HEADER.pack(MAGIC, UUID(snapshot_id).bytes, len(payload), len(compressed)) + compressed
    return body + TRAILER.pack(sha256(body).digest(), len(body) + TRAILER.size, END)


def _header(stream, end):
    offset = stream.tell()
    head = stream.read(HEADER.size)
    if len(head) != HEADER.size:
        raise ValueError(f"truncated frame at {offset}")
    magic, identity, size, length = HEADER.unpack(head)
    total = HEADER.size + length + TRAILER.size
    if magic != MAGIC or offset + total > end:
        raise ValueError(f"invalid frame header at {offset}")
    return head, str(UUID(bytes=identity)), size, length, total


def find_offset(stream, end, sid):
    """Walk headers only, so a damaged compressed payload cannot mask a later frame."""
    while stream.tell() < end:
        offset = stream.tell()
        _, identity, _, _, total = _header(stream, end)
        if identity == sid:
            return offset
        stream.seek(offset + total)
    return None


def read_frame(stream, end):
    """Read exactly one committed frame, bounded even if a length field was damaged."""
    offset = stream.tell()
    head, identity, size, length, total = _header(stream, end)
    rest = stream.read(length + TRAILER.size)
    if len(rest) != length + TRAILER.size:
        raise ValueError(f"truncated frame at {offset}")
    checksum, count, marker = TRAILER.unpack_from(rest, length)
    if marker != END or count != total or checksum != sha256(head + rest[:length]).digest():
        raise ValueError(f"frame checksum or footer mismatch at {offset}")
    try:
        payload = zlib.decompress(rest[:length])
    except zlib.error as exc:
        raise ValueError(f"invalid compression at {offset}") from exc
    if len(payload) != size:
        raise ValueError(f"invalid payload size at {offset}")
    return identity, payload, head + rest


def atomic(path, data):
    """Replace a checksummed metadata file. The caller syncs the containing directory."""
    fd, tmp = mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(sha256(data).digest() + data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def checked(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"invalid archive file: {path}")
    data = path.read_bytes()
    if sha256(data[32:]).digest() != data[:32]:
        raise ValueError(f"checksum mismatch: {path}")
    return data[32:]


class Journal:
    """All access is scoped to one directory lock, including cross-process writers."""
    def __init__(self, root, fd, catalog):
        self.root = root
        self.fd = fd
        self.epoch = catalog["epoch"]
        self.segments = catalog["segments"]

    def commit(self):
        catalog = {"version": 1, "epoch": self.epoch, "segments": self.segments}
        data = encode(catalog)
        atomic(self.root / CATALOG, data)
        os.fsync(self.fd)
        # Never acknowledge or reclaim old segments until a second copy is durable.
        atomic(self.root / MIRROR, data)
        os.fsync(self.fd)

    def path(self, seg):
        return self.root / (seg["id"] + ".seg")

    def check(self, seg):
        path = self.path(seg)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size < seg["end"]:
            raise ValueError(f"invalid or truncated committed segment: {path}")
        return info.st_size

    def _truncate_tail(self, seg):
        if self.check(seg) > seg["end"]:
            with self.path(seg).open("r+b") as fp:
                fp.truncate(seg["end"])
                os.fsync(fp.fileno())

    def recover(self):
        """Discard unpublished tails and obsolete files only inside our private log."""
        # Repair a missing/damaged copy or a crash between the two metadata writes
        # before truncating any files referenced by the older copy.
        try:
            repair = checked(self.root / CATALOG) != checked(self.root / MIRROR)
        except (FileNotFoundError, ValueError):
            repair = True
        if repair:
            self.commit()
        for seg in self.segments:
            self._truncate_tail(seg)
        self._reclaim()

    def _reclaim(self):
        live = {s["id"] for s in self.segments}
        for path in self.root.iterdir():
            if (re.fullmatch(r"[0-9a-f]{32}\.seg", path.name) and path.stem not in live
                    or re.fullmatch(r"\.pending-[a-z0-9_]{8}", path.name)):
                path.unlink()
        os.fsync(self.fd)

    def _create(self, stream, low, high):
        return dict(id=uuid4().hex, stream=stream, created=time.time(), count=0, end=0,
                    chain="", sealed=False, low=low, high=high)

    def _write(self, seg, frames):
        new = seg["count"] == 0
        if not new:
            self._truncate_tail(seg)
        with self.path(seg).open("xb" if new else "ab") as fp:
            for frame in frames:
                fp.write(frame)
                seg["count"] += 1
                seg["end"] += len(frame)
                seg["chain"] = chain(seg["chain"], frame)
            fp.flush()
            os.fsync(fp.fileno())
        if new:
            os.fsync(self.fd)

    def append(self, stream, frame, low, high):
        seg = next((s for s in reversed(self.segments) if not s["sealed"] and s["stream"] == stream), None)
        sealed = None
        if seg and (seg["count"] >= MAX_FRAMES or seg["end"] + len(frame) > MAX_BYTES
                    or time.time() - seg["created"] >= MAX_SECONDS):
            seg["sealed"] = True
            sealed, seg = seg, None
        if seg is None:
            seg = self._create(stream, low, high)
            self.segments.append(seg)
        seg["low"] = min(seg["low"], low)
        seg["high"] = max(seg["high"], high)
        self._write(seg, [frame])
        self.commit()
        return seg, sealed

    def rewrite(self, replacements):
        """Copy retained frames verbatim, switch all references once, then reclaim old files."""
        if not replacements:
            return
        new = []
        for seg in self.segments:
            if seg["id"] not in replacements:
                new.append(seg)
                continue
            frames = replacements[seg["id"]]
            if frames is not None:
                copy = self._create(seg["stream"], seg["low"], seg["high"])
                self._write(copy, frames)
                if not copy["count"]:
                    raise ValueError("empty replacement segment")
                copy["sealed"] = True
                new.append(copy)
        self.segments = new
        self.epoch += 1
        self.commit()
        self._reclaim()


def chain(previous, frame):
    return sha256(bytes.fromhex(previous) + frame[-TRAILER.size:]).hexdigest()


@contextmanager
def open_log(store, *, write=False, create=False):
    # Use a private namespace. Stray files in a user-provided store never become log files.
    root = Path(store).resolve() / "segments"
    if create:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        try:
            data = checked(root / CATALOG)
        except (FileNotFoundError, ValueError):
            try:
                data = checked(root / MIRROR)
            except (FileNotFoundError, ValueError):
                if (not (create and write) or any(root.glob("*.seg"))
                        or any(os.path.lexists(root / name) for name in (CATALOG, MIRROR))):
                    raise ValueError(f"missing or damaged archive catalog: {root}") from None
                data = None
        if data is not None:
            catalog = json.loads(data)
        else:
            catalog = {"version": 1, "epoch": 0, "segments": []}
            journal = Journal(root, fd, catalog)
            journal.commit()
            for directory in (root.parent, root.parent.parent):
                parent = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)
        if catalog["version"] != 1 or any(not re.fullmatch("[0-9a-f]{32}", s["id"])
                                          for s in catalog["segments"]):
            raise ValueError("invalid log catalog or unsupported version")
        yield Journal(root, fd, catalog)
    finally:
        os.close(fd)
