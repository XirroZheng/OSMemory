"""L4 orchestrates read-only retrieval. All archive access and factual comparisons belong to L3."""
from typing import TYPE_CHECKING

import model

from .episode import episodes
from .query import Query
from .ranking import top_k
from .report import SearchStats

if TYPE_CHECKING:
    from memory import MemoryReader


def _reference(reader, query, target):
    if query.reference_snapshot_id is None:
        finished_at = query.reference["finished_at"] if query.reference is not None else None
        return query.reference_rows(), query.boot_id, finished_at
    frame = reader.get_frame(query.reference_snapshot_id, query.parameter_ids, **target, boot_id=query.boot_id)
    reference = {key: event["observation"] for key, event in frame["fields"].items() if event["status"] == "ok"}
    if not reference:
        raise ValueError("reference snapshot has no successful reading for this target and selection")
    return reference, frame["boot_id"], frame["finished_at"]


def _run(reader, query, *, compact):
    target = dict(experiment=query.experiment, host_id=query.host_id, scope=query.scope,
                  instance_id=query.instance_id)
    reference, boot, finished_at = _reference(reader, query, target)
    until = query.reference_end(finished_at) if finished_at is not None else query.until
    # Excluding the reference can leave a valid request with no earlier rounds.
    if query.since is not None and until is not None and model.timestamp(query.since) >= model.timestamp(until):
        frames = ()
    else:
        frames = reader.iter_frames(query.parameter_ids, **target, boot_id=boot, since=query.since, until=until)
    stats = SearchStats()
    compare = reader.compare_observations
    candidates = episodes(stats.scan(frames), query.change, compare, stats)
    hits = top_k(candidates, query, reference, compare, stats, compact=compact)
    return {"target": dict(target, boot_id=boot), "parameter_ids": list(query.parameter_ids),
            "since": query.since, "until": until, "reference_snapshot_id": query.reference_snapshot_id,
            "reference_ids": list(reference), "stats": stats.summary(len(hits)), "hits": hits}


def search(reader: "MemoryReader", query: Query) -> list[dict]:
    """Return selected observations and optionally enrich only their endpoints."""
    hits = _run(reader, query, compact=False)["hits"]
    if query.include_context and hits:
        names = ("before", "after") if query.change else ("frame",)
        frames = [hit[name] for hit in hits for name in names]
        contexts = reader.contexts_for_frames(frames)
        for frame in frames:
            frame["context"] = contexts[frame["snapshot_id"]]
    return hits


def search_report(reader: "MemoryReader", query: Query) -> dict:
    """Return selection statistics, ranking evidence and snapshot references without raw payloads."""
    return _run(reader, query, compact=True)
