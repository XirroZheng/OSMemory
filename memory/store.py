"""Map verified frames to observations, target-specific gaps and L4 timelines."""
from collections import defaultdict
from dataclasses import dataclass

import model
from snapshot import comparison, log
from . import index


def sync(root):
    return index.maintain(root)


def rebuild(root):
    return index.maintain(root, rebuild=True)


def summary(row):
    fields = ("snapshot_id", "experiment_id", "status", "snapshot_version", "host_id", "boot_id",
              "started_at", "finished_at", "counts")
    return {k: row[k] for k in fields}


def list_snapshots(root, *, experiment=None, since=None, until=None):
    with log.open_log(root) as journal:
        rows = index.rows(journal, experiment=experiment, since=since, until=until)
        start, end = since and index.utc(since), until and index.utc(until)
        return [dict(summary(row), source_dir=str(journal.root)) for row in sorted(rows, key=index.order)
                if (not start or start <= row["finished_at"]) and (not end or row["finished_at"] < end)]


def get_snapshot(root, snapshot_id):
    with log.open_log(root) as journal:
        row = index.lookup(journal, [snapshot_id])[snapshot_id]
        archive = index.read(journal, row)
        return dict(manifest=archive.manifest, context=archive.context, source_dir=str(journal.root))


@dataclass(frozen=True)
class Entry:
    key: str
    scope: str
    instance: str | None
    status: str
    instant: str
    sid: str
    line: int
    data: dict

    @property
    def order(self):
        return self.instant, self.sid, self.line


def entries(archive, keys=None):
    sid = archive.manifest["snapshot_id"]
    for line, row in enumerate(archive.context["records"], 1):
        key = row["parameter_id"]
        if keys is None or key in keys:
            target = row["target"]
            yield Entry(key, target["scope"], target["instance_id"], row["status"],
                        index.utc(row["observed_at"]), sid, line, row)
    for skip in archive.context["skipped"]:
        key = skip["parameter_id"]
        if keys is None or key in keys:
            yield Entry(key, skip["scope"], skip.get("instance_id"), "skipped",
                        index.utc(archive.manifest["finished_at"]), sid, 0, skip)


def relevant(states):
    """Latest attempt, last success and the most recent error since that success."""
    for i, entry in enumerate(sorted(states, key=lambda e: e.order, reverse=True)):
        if not i or entry.status != "skipped":
            yield entry
        if entry.status == "ok":
            break


class Round:
    def __init__(self, journal, row, keys):
        archive = index.read(journal, row)
        self.row = row
        self.manifest = archive.manifest
        self._selection = None
        self.by_key = defaultdict(list)
        for entry in entries(archive, keys):
            self.by_key[entry.key].append(entry)

    def selection(self, key):
        if self._selection is None:
            self._selection = comparison.SelectionView(self.manifest)
        return self._selection.for_key(key)

    def event(self, key, entry=None, gap=None):
        sid = self.row["snapshot_id"]
        # Logical provenance survives byte-for-byte compaction to another segment.
        location = {"snapshot_id": sid}
        event = dict(snapshot_id=sid, experiment_id=self.row["experiment_id"], parameter_id=key,
                     status=gap or (entry.status if entry else comparison.gap_status(self.manifest, key)),
                     observation=None, provenance=location)
        if entry and entry.line:
            location["line"] = entry.line
            event["observation"] = entry.data
        else:
            event.update(snapshot_finished_at=self.row["finished_at"], selection=self.selection(key),
                         issues=self.manifest["issues"])
            location["field"] = "skipped" if entry else "selection"
            if entry:
                event["skip"] = entry.data
        return event

    def target(self, key, scope, instance, cutoff):
        gap = None
        for entry in self.by_key.get(key, ()):
            if entry.scope != scope:
                gap = gap or "other_scope"
            elif entry.instance is None:
                return self.event(key, entry, "unbound")
            elif entry.instance != instance:
                gap = "other_instance"
            elif entry.instant > cutoff:
                return self.event(key, gap="after_cutoff")
            else:
                return self.event(key, entry)
        return self.event(key, gap=gap)

    def frame(self, keys, scope, instance):
        fields = {k: self.target(k, scope, instance, self.row["finished_at"]) for k in keys}
        return dict(summary(self.row), scope=scope, instance_id=instance, fields=fields)


def history(root, parameter_ids, *, experiment=None, since=None, until=None,
            host_id=None, boot_id=None, scope=None, instance_id=None):
    keys = set(model.parameter_ids(parameter_ids))
    model.time_bounds(since, until)
    start, end = since and index.utc(since), until and index.utc(until)
    targeted = scope is not None or instance_id is not None
    results = []
    with log.open_log(root) as journal:
        rows = index.rows(journal, experiment=experiment, host_id=host_id, boot_id=boot_id, since=since, until=until,
                          scope=scope, instance_id=instance_id, keys=keys if targeted else None)
        for row in rows:
            current = Round(journal, row, keys)
            for key in keys:
                for entry in current.by_key.get(key, (None,)):
                    if targeted and (not entry or scope is not None and scope != entry.scope
                                     or instance_id is not None and instance_id != entry.instance):
                        continue
                    instant = entry.instant if entry else row["finished_at"]
                    if (not start or instant >= start) and (not end or instant < end):
                        order = (instant, row["snapshot_id"], entry.line if entry else 0, key)
                        results.append((order, current.event(key, entry)))
    return [event for _, event in sorted(results, key=lambda pair: pair[0])]


def get_frame(root, snapshot_id, parameter_ids, *, experiment, host_id, scope, instance_id, boot_id=None):
    model.check_ids(experiment, host_id, scope, instance_id)
    keys = model.parameter_ids(parameter_ids)
    with log.open_log(root) as journal:
        rows = index.lookup(journal, [snapshot_id], experiment=experiment, host_id=host_id, boot_id=boot_id)
        return Round(journal, rows[snapshot_id], set(keys)).frame(keys, scope, instance_id)


def iter_frames(root, parameter_ids, *, experiment, host_id, scope, instance_id,
                boot_id=None, since=None, until=None, batch_size=64):
    """Freeze the committed prefix. No directory lock spans a yield to L4."""
    model.check_ids(experiment, host_id, scope, instance_id)
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError("batch_size must be positive")
    keys = model.parameter_ids(parameter_ids)
    wanted = set(keys)
    size = min(batch_size, max(1, 8192 // len(keys)))
    with log.open_log(root) as journal:
        epoch = journal.epoch
        selected = list(index.segments(journal, experiment=experiment, host_id=host_id, boot_id=boot_id,
                                       since=since, until=until))
    start, end = since and index.utc(since), until and index.utc(until)
    for group in index.groups(selected):
        with log.open_log(root) as journal:
            if journal.epoch != epoch:
                raise ValueError("history changed during retrieval, retry the query")
            rows = [r for r in index.rows(journal, selected=group)
                    if (not start or start <= r["finished_at"]) and (not end or r["finished_at"] < end)]
            rows.sort(key=index.order)
        for i in range(0, len(rows), size):
            with log.open_log(root) as journal:
                if journal.epoch != epoch:
                    raise ValueError("history changed during retrieval, retry the query")
                batch = [Round(journal, r, wanted).frame(keys, scope, instance_id) for r in rows[i:i + size]]
            yield from batch
