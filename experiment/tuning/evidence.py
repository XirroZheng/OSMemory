"""Check L3 reconstruction against an index-independent scan and the measurement log."""

import json
from pathlib import Path

from memory import MemoryReader
from memory.trials import ArchivedTrial
from snapshot import log, store

from .measure import FIELDS, check_settings, counters, trial_result
from .protocol import REF


def _restore(reader, target, raw, cutoffs):
    frames = list(reader.iter_frames(FIELDS, **target))
    contexts = reader.contexts_for_frames(frames)
    if len(frames) != len(raw) or contexts.keys() != raw.keys():
        raise ValueError("indexed history differs from raw journal")
    for frame in frames:
        sid = frame["snapshot_id"]
        context = contexts[sid]
        for key in FIELDS:
            field = context["fields"][key]
            event = field["last_success"]
            line, record = raw[sid][target["instance_id"], key]
            if (
                context["anchor"]["snapshot_id"] != sid
                or field["coverage_at_anchor"] != "ok"
                or not event
                or field["latest_attempt"] != event
                or field["latest_failure_since_success"] is not None
                or event["snapshot_id"] != sid
                or event["provenance"] != {"snapshot_id": sid, "line": line}
                or event["observation"] != record
                or frame["fields"][key]["observation"] != record
            ):
                raise ValueError(f"incorrect historical evidence: {sid} {key}")

    for at, before in cutoffs:
        # At the end of measurement the post frame has started but has not finished.
        point = reader.context_at(FIELDS, at=at, **target)
        if point["anchor"]["snapshot_id"] != before or any(
            field["last_success"]["snapshot_id"] != before for field in point["fields"].values()
        ):
            raise ValueError("cutoff did not recover the last completed frame")

    missing = "linux.cgroup.memory.current"
    field = reader.context_at([missing], at=frames[-1]["finished_at"], **target)["fields"][missing]
    if field["coverage_at_anchor"] != "not_requested" or field["latest_attempt"] or field["last_success"]:
        raise ValueError("unrequested field acquired evidence")


def audit_stage(folder, service, tables):
    """Audit one complete, fixed-cgroup stage already validated by source_bank."""
    root = folder / "memory"
    reader = MemoryReader(root)
    samples = {s.trial.trial_id: s for table in tables.values() for row in table.values() for s in row.samples}
    rows = [json.loads(line) for line in (folder / "rows.jsonl").read_text().splitlines()]
    snapshots = {}
    with log.open_log(root) as journal:
        for seg in journal.segments:
            for archive in store.scan(journal, seg):
                sid = archive.manifest["snapshot_id"]
                if sid in snapshots or archive.manifest["experiment_id"] != service:
                    raise ValueError("unexpected snapshot in stage")
                snapshots[sid] = archive.context
    ids = {sid for s in samples.values() for sid in (s.before, s.after)}
    if not rows or len(rows) != len(samples) or len(ids) != 2 * len(rows) or snapshots.keys() != ids:
        raise ValueError("incomplete or surplus windows or snapshots")

    cutoffs = []
    for row in rows:
        sample = ArchivedTrial(trial_result(row), *row["snapshots"])
        if samples.pop(row["trial"], None) != sample:
            raise ValueError("measurement row and indexed trial disagree")
        before, after = snapshots[sample.before], snapshots[sample.after]
        if row["endpoints"] != [before["finished_at"], after["started_at"]]:
            raise ValueError("window timestamps disagree with snapshots")
        for ctx in (before, after):
            check_settings(ctx, row["settings"])
        for name in ("foreground", "batch"):
            old, new = (counters(ctx, Path(name)) for ctx in (before, after))
            if row[name] != {key: value - old[key] for key, value in new.items()}:
                raise ValueError("counter delta disagrees with snapshots")
        if row["config"] == REF:
            cutoffs.append((row["endpoints"][1], sample.before))

    first = next(iter(snapshots.values()))
    host = first["observer"]
    groups = {Path(r["target"]["locator"]["path"]).name: r["target"]["instance_id"] for r in first["records"]}
    fg, bg = groups["foreground"], groups["batch"]
    expected = {(group, key) for group in (fg, bg) for key in FIELDS}
    raw = {}
    for sid, ctx in snapshots.items():
        records = ctx["records"]
        fields = {(r["target"]["instance_id"], r["parameter_id"]): (i, r) for i, r in enumerate(records, 1)}
        if (ctx["observer"] != host or ctx["status"] != "complete"
                or len(records) != len(expected) or fields.keys() != expected):
            raise ValueError(f"unexpected stage coverage: {sid}")
        for key in FIELDS:
            if reader.compare_observations(fields[fg, key][1], fields[bg, key][1]) != "no_matching_observation":
                raise ValueError("compared observations of different instances")
        raw[sid] = fields

    for instance in (fg, bg):
        target = dict(experiment=service, host_id=host["host_id"], boot_id=host["boot_id"],
                      scope="cgroup", instance_id=instance)
        _restore(reader, target, raw, cutoffs)
    return dict(windows=len(rows), snapshots=len(raw), config_readbacks=len(raw),
                counter_deltas=2 * len(rows), restored_fields=2 * len(raw) * len(FIELDS),
                cutoff_queries=2 * len(cutoffs), cross_instance_rejections=len(raw) * len(FIELDS),
                unrequested_fields=2)
