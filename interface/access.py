"""Validation and time bounds for a single trusted host binding."""
from contextlib import contextmanager
import sqlite3

import model
from .output import Rejected


def require(condition, code="invalid_request"):
    if not condition:
        raise Rejected(code)


def keys(value, allowed):
    require(isinstance(value, dict) and value.keys() <= allowed)


@contextmanager
def archive_read():
    """Keep storage failures separate from request validation and successful empty results."""
    try:
        yield
    except sqlite3.Error:
        raise Rejected("index_unavailable") from None
    except ValueError as exc:
        message = str(exc)
        if message.startswith(("snapshot unavailable", "snapshot is unavailable", "reference snapshot has no")):
            raise Rejected("unavailable") from None
        if message.startswith("history changed"):
            raise Rejected("history_changed") from None
        if message.startswith("expected a current OS-Mem index"):
            raise Rejected("index_unavailable") from None
        if message.startswith("since must be earlier"):
            raise Rejected("invalid_request") from None
        raise Rejected("evidence_invalid") from None
    except (OSError, KeyError, TypeError):
        raise Rejected("evidence_invalid") from None


class Archive:
    """Apply the same access window to direct reads, context evidence and L4 references."""
    def __init__(self, reader, since, until):
        self.reader = reader
        self.since, self.until = since, until
        self.start, self.end = model.time_bounds(since, until)
        self.compare_observations = reader.compare_observations
        self.iter_frames = reader.iter_frames

    def visible(self, instant):
        time = model.timestamp(instant)
        return (self.start is None or time >= self.start) and (self.end is None or time < self.end)

    def window(self, since, until):
        since = self.since if since is None else since
        until = self.until if until is None else until
        start, end = model.time_bounds(since, until)
        require(self.start is None or start >= self.start, "unavailable")
        require(self.end is None or end <= self.end, "unavailable")
        return dict(since=since, until=until)

    def get_frame(self, snapshot_id, parameter_ids, **target):
        model.check_ids(snapshot_id)
        frame = self.reader.get_frame(snapshot_id, parameter_ids, **target)
        require(self.visible(frame["finished_at"]), "unavailable")
        return frame
