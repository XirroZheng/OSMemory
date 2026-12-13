"""Verified snapshot archive index and read-only observation history."""
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import timezone
import json
import os
from pathlib import Path
import sqlite3

import model
from snapshot import comparison, store as snapshots


DEFAULT_DB = Path(__file__).resolve().parent / "osmemory.sqlite3"
APPLICATION_ID = 0x4F534D45
SCHEMA_VERSION = 7
DDL = (
    """CREATE TABLE snapshots (
        id INTEGER PRIMARY KEY, snapshot_id TEXT NOT NULL UNIQUE, experiment_id TEXT NOT NULL,
        started_at TEXT NOT NULL, finished_at TEXT NOT NULL, source_dir TEXT NOT NULL UNIQUE,
        digest TEXT NOT NULL, file_stamp BLOB NOT NULL, host_id TEXT NOT NULL, boot_id TEXT NOT NULL,
        snapshot_version TEXT NOT NULL, status TEXT NOT NULL, counts TEXT NOT NULL
    )""",
    """CREATE TABLE entries (
        snapshot_fk INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
        parameter_id TEXT NOT NULL, scope TEXT NOT NULL, instance_id TEXT,
        instant TEXT NOT NULL, status TEXT NOT NULL, line INTEGER,
        byte_offset INTEGER, byte_length INTEGER, checksum BLOB,
        CHECK ((status='skipped' AND line IS NULL AND byte_offset IS NULL
                AND byte_length IS NULL AND checksum IS NULL) OR
               (status IN ('ok','read_error') AND instance_id IS NOT NULL AND line IS NOT NULL
                AND byte_offset IS NOT NULL AND byte_length IS NOT NULL AND checksum IS NOT NULL
                AND line>0 AND byte_offset>=0 AND byte_length>0 AND length(checksum)=32))
    )""",
    "CREATE INDEX by_stream ON snapshots(host_id,experiment_id,finished_at,snapshot_id)",
    "CREATE INDEX by_experiment ON snapshots(experiment_id,finished_at,snapshot_id)",
    "CREATE INDEX series ON entries(parameter_id,scope,instance_id,status,instant DESC)",
    "CREATE INDEX by_snapshot ON entries(snapshot_fk,parameter_id)",
    """CREATE TABLE pending_deletes (
        snapshot_id TEXT PRIMARY KEY, source_dir TEXT NOT NULL, digest TEXT NOT NULL
    )""",
)


def utc(text):
    """Fixed-width UTC text for chronological SQLite range queries."""
    return _utc_text(model.timestamp(text))


def _utc_text(instant):
    return instant.astimezone(timezone.utc).isoformat(timespec="microseconds")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def check_database(db, *, initialize=False):
    app = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if (app, version) == (APPLICATION_ID, SCHEMA_VERSION):
        return
    empty = (app, version) == (0, 0) and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    if not (initialize and empty):
        raise ValueError("expected a current OS-Mem index or an empty database")
    for statement in DDL:
        db.execute(statement)
    db.execute(f"PRAGMA application_id={APPLICATION_ID}")
    db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


@contextmanager
def connection(database, *, write=False):
    path = Path(database).resolve()
    if write:
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        check_database(db, initialize=write)
        if write:
            finish_deletes(db)
        yield db


def _entries(archive, fk, finish):
    for line, (row, position) in enumerate(zip(archive.context["records"], archive.locations, strict=True), 1):
        key, _, _, scope, instance = model.observation_key(row)
        yield (fk, key, scope, instance, utc(row["observed_at"]), row["status"], line, *position)
    for skip in archive.context["skipped"]:
        yield (fk, skip["parameter_id"], skip["scope"], skip.get("instance_id"),
               finish, "skipped", None, None, None, None)


def _register(db, archive):
    manifest = archive.manifest
    stamp = snapshots.file_stamp(archive.directory)
    source = str(archive.directory.resolve(strict=True))
    sid = manifest["snapshot_id"]
    fingerprint = snapshots.digest(manifest)
    existing = db.execute("SELECT digest FROM snapshots WHERE snapshot_id=?", (sid,)).fetchone()
    if existing:
        if existing[0] != fingerprint:
            raise ValueError(f"{sid}: same snapshot ID with different contents")
        db.execute("UPDATE snapshots SET source_dir=?,file_stamp=? WHERE snapshot_id=?", (source, stamp, sid))
        return False
    finish = utc(manifest["finished_at"])
    observer = manifest["observer"]
    fk = db.execute("""INSERT INTO snapshots(snapshot_id,experiment_id,started_at,finished_at,source_dir,
                 digest,file_stamp,host_id,boot_id,snapshot_version,status,counts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (sid, manifest["experiment_id"], utc(manifest["started_at"]), finish, source, fingerprint,
                     stamp, observer["host_id"], observer["boot_id"], manifest["snapshot_version"],
                     manifest["status"], encode(manifest["counts"]))).lastrowid
    db.executemany("""INSERT INTO entries(snapshot_fk,parameter_id,scope,instance_id,instant,status,
                      line,byte_offset,byte_length,checksum) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                   _entries(archive, fk, finish))
    return True


def register(database, archive: snapshots.Archive):
    """Register a just-published archive without reading or serializing its observations again."""
    with connection(database, write=True) as db:
        return _register(db, archive)


def import_one(db, source):
    return _register(db, snapshots.open_archive(source))


def import_batch(db, directories):
    result = {"inserted": 0, "already_indexed": 0}
    for source in directories:
        result["inserted" if import_one(db, source) else "already_indexed"] += 1
    return result


def ingest(database, directories):
    with connection(database, write=True) as db:
        return import_batch(db, directories)


def archive_index(db, root):
    """Fetch directory metadata once for a maintenance pass, including protected versions."""
    if db is None:
        return {}
    root = Path(root).resolve(strict=True)
    rows = db.execute("""SELECT id,snapshot_id,experiment_id,host_id,boot_id,finished_at,source_dir,
                         digest,file_stamp FROM snapshots""")
    return {row["source_dir"]: row for row in rows if Path(row["source_dir"]).parent == root}


def sync(database, root=snapshots.DEFAULT_STORE):
    """Index new archives and verify any files that changed since registration."""
    with connection(database, write=True) as db:
        result = {"inserted": 0, "already_indexed": 0}
        known = archive_index(db, root)
        for path in snapshots.archive_dirs(root):
            prior = known.get(str(path))
            if prior and snapshots.file_stamp(path) == prior["file_stamp"]:
                result["already_indexed"] += 1
                continue
            result["inserted" if import_one(db, path) else "already_indexed"] += 1
        return result


def rebuild(database, root=snapshots.DEFAULT_STORE):
    """Replace the index transactionally. Invalid snapshots roll back the entire rebuild."""
    with connection(database, write=True) as db:
        db.execute("DELETE FROM snapshots")
        return import_batch(db, snapshots.archive_dirs(root))


def get_snapshot(database, snapshot_id):
    model.check_ids(snapshot_id)
    with connection(database) as db:
        item = db.execute("SELECT source_dir,digest FROM snapshots WHERE snapshot_id=?", (snapshot_id,)).fetchone()
        if item is None:
            raise ValueError(f"unknown snapshot: {snapshot_id}")
        manifest, context = snapshots.load_context(Path(item["source_dir"]))
        if snapshots.digest(manifest) != item["digest"]:
            raise ValueError(f"{snapshot_id}: source no longer matches the indexed snapshot")
        return {"manifest": manifest, "context": context, "source_dir": item["source_dir"]}


def summary(row):
    fields = ("snapshot_id", "experiment_id", "status", "snapshot_version", "host_id", "boot_id",
              "started_at", "finished_at")
    return {**{k: row[k] for k in fields}, "counts": json.loads(row["counts"])}


def indexed_rows(source, rows, *, previous=None):
    """Resolve only observation entries. Skips and coverage gaps live in the manifest."""
    locations = [snapshots.Location(r["byte_offset"], r["byte_length"], r["checksum"]) for r in rows]
    if previous is not None and snapshots.reusable_records(
            source["source_dir"], source["file_stamp"], locations, previous):
        manifest, records, observer = None, previous, source
    else:
        manifest, records = snapshots.read_indexed(source["source_dir"], source["digest"], locations)
        observer = manifest["observer"]
    for row, record in zip(rows, records, strict=True):
        identity = (row["parameter_id"], observer["host_id"], observer["boot_id"], row["scope"], row["instance_id"])
        if (model.observation_key(record) != identity or record["status"] != row["status"]
                or utc(record["observed_at"]) != row["instant"]):
            raise ValueError("observation and index disagree")
    return manifest, records


def filters(experiment, since, until, column="s.finished_at", *, host_id=None, boot_id=None,
            scope=None, instance_id=None):
    clauses, params = [], []
    for name, value in (("s.experiment_id", experiment), ("s.host_id", host_id), ("s.boot_id", boot_id),
                        ("e.scope", scope), ("e.instance_id", instance_id)):
        if value is not None:
            model.check_ids(value)
            clauses.append(f"{name}=?")
            params.append(value)
    start, end = model.time_bounds(since, until)
    for operator, bound in ((">=", start), ("<", end)):
        if bound is not None:
            clauses.append(f"{column}{operator}?")
            params.append(_utc_text(bound))
    return clauses, params


def list_snapshots(database, *, experiment=None, since=None, until=None):
    clauses, params = filters(experiment, since, until)
    query = "SELECT * FROM snapshots s" + (" WHERE " + " AND ".join(clauses) if clauses else "")
    with connection(database) as db:
        return [dict(summary(row), source_dir=row["source_dir"])
                for row in db.execute(query + " ORDER BY s.finished_at,s.snapshot_id", params)]


EVENT_COLUMNS = "s.snapshot_id,s.experiment_id,s.source_dir,s.finished_at,s.digest,e.*"


def history(database, parameter_ids, *, experiment=None, since=None, until=None,
            host_id=None, boot_id=None, scope=None, instance_id=None):
    """Union requested series in time order; without target filters also report coverage gaps."""
    ids = model.parameter_ids(parameter_ids)
    instant = "COALESCE(e.instant,s.finished_at)"
    clauses, params = filters(experiment, since, until, instant, host_id=host_id, boot_id=boot_id,
                              scope=scope, instance_id=instance_id)
    query = f"""WITH wanted(key) AS (SELECT value FROM json_each(?))
        SELECT {EVENT_COLUMNS}, w.key
        FROM snapshots s CROSS JOIN wanted w LEFT JOIN entries e ON e.snapshot_fk=s.id AND e.parameter_id=w.key"""
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += f" ORDER BY {instant},s.snapshot_id,e.line,w.key,e.scope"
    with connection(database) as db:
        return events(db.execute(query, [encode(ids), *params]))


def entry_order(row):
    return row["instant"], row["snapshot_id"], row["line"] or 0


def relevant_entries(latest):
    """Newest attempt, preceding success and any newer read error, in reverse time order."""
    for index, row in enumerate(sorted(latest.values(), key=entry_order, reverse=True)):
        if index == 0 or row["status"] != "skipped":
            yield row
        if row["status"] == "ok":
            break


def events(rows, *, frames=None):
    """Batch lookups by archive and restore the requested order."""
    groups = defaultdict(list)
    result = []
    for row in rows:
        groups[row["snapshot_id"]].append((len(result), row))
        result.append(None)
    for group in groups.values():
        source = group[0][1]
        frame = frames.get(source["snapshot_id"]) if frames else None
        batch = _round_events(source, [row for _, row in group], frame)
        for (index, _), event in zip(group, batch, strict=True):
            result[index] = event
    return result


def _round_events(source, rows, frame=None):
    """Resolve a round in caller order. A gap also requires the verified manifest."""
    reads = [r for r in rows if r["line"] is not None]
    gaps = len(reads) != len(rows)
    previous = None
    if frame and not gaps:
        previous = [frame["fields"][row["key"]]["observation"] for row in reads]
    manifest, records = indexed_rows(source, reads, previous=previous)
    observations = iter(records)
    if gaps:
        skips = {item["parameter_id"]: item for item in manifest["skipped"]}
        view = comparison.SelectionView(manifest)
    path = source["source_dir"]
    for row in rows:
        key = row["key"]
        event = {"snapshot_id": source["snapshot_id"], "experiment_id": source["experiment_id"],
                 "parameter_id": key, "status": row["status"], "observation": None}
        if row["line"] is not None:
            event.update(observation=next(observations), provenance=snapshots.provenance(path, line=row["line"]))
        else:
            event.update(snapshot_finished_at=source["finished_at"], selection=view.for_key(key),
                         issues=manifest["issues"])
            if row["status"] == "skipped":
                skip = skips[key]
                if (skip["scope"], skip.get("instance_id")) != (row["scope"], row["instance_id"]):
                    raise ValueError("skip and index disagree")
                event.update(skip=skip, provenance=snapshots.provenance(path, field="skipped"))
            elif row["status"] == "unbound":
                event.update(skip=skips[key], provenance=snapshots.provenance(path, field="skipped"))
            else:
                event.update(status=row["status"] or comparison.gap_status(manifest),
                             provenance=snapshots.provenance(path, field="selection"))
        yield event


def target_coverage(rows, scope, instance_id, cutoff):
    """Classify missing or out-of-scope evidence identically for history frames and context_at."""
    result = {}
    for row in rows:
        key = row["parameter_id"]
        if row["scope"] != scope:
            result.setdefault(key, "other_scope")
        elif row["instance_id"] is None:
            result[key] = "unbound"
        elif row["instance_id"] == instance_id:
            result[key] = "after_cutoff" if row["instant"] > cutoff else row["status"]
        elif result.get(key) in (None, "other_scope"):
            result[key] = "other_instance"
    return result


def _frame(source, rows, keys, scope, instance_id):
    statuses = target_coverage(rows, scope, instance_id, source["finished_at"])
    matched = {r["key"]: r for r in rows if r["scope"] == scope and r["instance_id"] == instance_id
               and r["instant"] <= source["finished_at"]}
    # Missing targets keep their place in the timeline. Never borrow another instance's reading.
    selected = [matched[key] if key in matched else {"key": key, "status": statuses.get(key), "line": None}
                for key in keys]
    fields = {event["parameter_id"]: event for event in _round_events(source, selected)}
    return {**summary(source), "scope": scope, "instance_id": instance_id, "fields": fields}


def frame_entries(db, sources, encoded_keys, *, coverage_only=False):
    """Keep all instances for gap classification. Only actual reads need byte ranges."""
    columns = "snapshot_fk,parameter_id,scope,instance_id,instant,status" if coverage_only else "e.*,e.parameter_id AS key"
    grouped = defaultdict(list)
    for entry in db.execute(f"""SELECT {columns} FROM entries e
            WHERE snapshot_fk IN (SELECT value FROM json_each(?))
              AND parameter_id IN (SELECT value FROM json_each(?))""",
            (encode([item["id"] for item in sources]), encoded_keys)):
        grouped[entry["snapshot_fk"]].append(entry)
    return grouped


def anchors(db, snapshot_ids, experiment, host_id):
    """Resolve exact IDs in a single stream, or fail the entire request."""
    model.check_ids(experiment, host_id, *snapshot_ids)
    rows = db.execute("""SELECT * FROM snapshots WHERE experiment_id=? AND host_id=?
                         AND snapshot_id IN (SELECT value FROM json_each(?))""",
                      (experiment, host_id, encode(list(snapshot_ids))))
    result = {row["snapshot_id"]: row for row in rows}
    if len(result) != len(snapshot_ids):
        raise ValueError("snapshot unavailable in the requested stream")
    return result


def get_frame(database, snapshot_id, parameter_ids, *, experiment, host_id, scope, instance_id, boot_id=None):
    """Resolve one exact round without importing unrelated observations or a prior value."""
    model.check_ids(scope, instance_id)
    if boot_id is not None:
        model.check_ids(boot_id)
    keys = model.parameter_ids(parameter_ids)
    with connection(database) as db:
        source = anchors(db, [snapshot_id], experiment, host_id)[snapshot_id]
        if boot_id is not None and source["boot_id"] != boot_id:
            raise ValueError("snapshot unavailable in the requested stream")
        entries = frame_entries(db, [source], encode(keys))
        return _frame(source, entries[source["id"]], keys, scope, instance_id)


def _archive_boundary(db, ceiling=None):
    """Track index IDs, since a new import may have an earlier observation timestamp."""
    bound = "" if ceiling is None else " WHERE id<=:ceiling"
    row = db.execute(f"""SELECT id,snapshot_id,(SELECT count(*) FROM snapshots{bound}) AS total
                         FROM snapshots{bound} ORDER BY id DESC LIMIT 1""", {"ceiling": ceiling}).fetchone()
    return tuple(row) if row else None


def _frame_batches(db, query, args, keys, batch_size):
    """Read bounded keyset pages. No cursor or SQLite read lock spans a yield."""
    boundary = _archive_boundary(db)
    if boundary is None:
        return
    ceiling = boundary[0]
    version = db.execute("PRAGMA data_version").fetchone()[0]
    encoded_keys = encode(keys)
    after = None
    while True:
        if after is not None:
            db.execute("BEGIN")
            current = db.execute("PRAGMA data_version").fetchone()[0]
            if current != version:
                if _archive_boundary(db, ceiling) != boundary:
                    raise ValueError("history changed during retrieval, retry the query")
                version = current
        seek = " AND (s.finished_at,s.snapshot_id)>(?,?)" if after else ""
        page = query + " AND s.id<=?" + seek + " ORDER BY s.finished_at,s.snapshot_id LIMIT ?"
        batch = db.execute(page, (*args, ceiling, *(after or ()), batch_size)).fetchall()
        if not batch:
            return
        by_round = frame_entries(db, batch, encoded_keys)
        db.commit()
        yield batch, by_round
        if len(batch) < batch_size:
            return
        after = batch[-1]["finished_at"], batch[-1]["snapshot_id"]


def iter_frames(database, parameter_ids, *, experiment, host_id, scope, instance_id,
                boot_id=None, since=None, until=None, batch_size=64):
    """Stream completed rounds for one target, retaining gaps and excluding later appends."""
    model.check_ids(experiment, host_id, scope, instance_id)
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError("batch_size must be positive")
    keys = model.parameter_ids(parameter_ids)
    clauses, args = filters(experiment, since, until, host_id=host_id, boot_id=boot_id)
    query = "SELECT s.* FROM snapshots s WHERE " + " AND ".join(clauses)
    # Keep wide selections from buffering dozens of complete machine-wide indexes.
    page_size = min(batch_size, max(1, 8192 // len(keys)))
    with connection(database) as db:
        for batch, by_round in _frame_batches(db, query, args, keys, page_size):
            for source in batch:
                yield _frame(source, by_round.pop(source["id"], ()), keys, scope, instance_id)


def finish_deletes(db):
    """Complete committed deletions, including after interruption between file and DB operations."""
    for row in db.execute("SELECT * FROM pending_deletes").fetchall():
        sid = row["snapshot_id"]
        snapshots.remove(row["source_dir"], sid, row["digest"])
        db.execute("DELETE FROM pending_deletes WHERE snapshot_id=?", (sid,))


def queue_removals(db, removals):
    for sid, path, fingerprint in removals:
        prior = db.execute("SELECT source_dir,digest FROM snapshots WHERE snapshot_id=?", (sid,)).fetchone()
        if prior and (prior["digest"] != fingerprint or prior["source_dir"] != str(path)):
            raise ValueError(f"{sid}: archive differs from indexed snapshot")
        snapshots.verify_removal(path, fingerprint)
        db.execute("INSERT INTO pending_deletes VALUES (?,?,?)", (sid, str(path), fingerprint))
        db.execute("DELETE FROM snapshots WHERE snapshot_id=?", (sid,))


def delete_experiment(database, experiment, root=snapshots.DEFAULT_STORE):
    """Remove an exact experiment from the selected archive and its index in this DB."""
    if not experiment or not experiment.strip():
        raise ValueError("experiment must be nonempty")
    root = Path(root).resolve(strict=True)
    with connection(database, write=True) as db:
        indexed = {r["snapshot_id"]: r for r in db.execute(
            "SELECT snapshot_id,source_dir,digest FROM snapshots WHERE experiment_id=?", (experiment,))}
        removals = {}
        for path, manifest in snapshots.experiment_archives(root, experiment):
            sid = manifest["snapshot_id"]
            removals[sid] = (sid, str(path), snapshots.digest(manifest))
        if indexed.keys() - removals.keys():
            raise ValueError("experiment has indexed sources missing from the selected archive")
        queue_removals(db, removals.values())
    # The first commit keeps a durable work list. A subsequent write also retries it.
    with connection(database, write=True):
        pass
    return {"experiment_id": experiment, "deleted_snapshots": len(removals)}
