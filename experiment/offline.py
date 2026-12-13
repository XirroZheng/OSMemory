"""Phase 1 offline checks for a single ordered stream, independently of the LLM."""
from contextlib import closing
from datetime import datetime, timedelta
import sqlite3
from time import perf_counter

from retrieval import Change, Query, search_report


def _same_event(event, row):
    if event is None or row is None:
        return event is row
    return (event["snapshot_id"] == row["snapshot_id"]
            and event["status"] == row["status"]
            and event["observation"].get("value") == row["value"])


def _context(reader, case):
    """Only raw observations up to the anchor are admissible as ground truth."""
    target = {k: v for k, v in case["target"].items() if k != "boot_id"}
    rows = case["rows"][:case["center"] + 1]
    anchor = rows[-1]
    key = case["key"]
    result = reader.context_at([key], **target, at=anchor["finished_at"])
    field = result["fields"][key]
    attempt = success = failure = None
    for row in rows:
        if row["status"] == "ok":
            attempt = success = row
            failure = None
        elif row["status"] == "read_error":
            attempt = failure = row

    checks = dict(
        anchor_ok=(result["anchor"] or {}).get("snapshot_id") == anchor["snapshot_id"],
        coverage_ok=field["coverage_at_anchor"] == anchor["status"],
        last_success_ok=_same_event(field["last_success"], success),
        latest_attempt_ok=_same_event(field["latest_attempt"], attempt),
        latest_failure_ok=_same_event(field["latest_failure_since_success"], failure),
    )
    # Stale means a carried value is passed off as fresh, even if its value happens to agree.
    return dict(checks, context_ok=all(checks.values()),
                locf_stale=success is not None and success is not anchor)


def _sql_edges(rows, center):
    """Single identity, boot, key and raw string type, ordered by replay position."""
    statement = """
        WITH pairs AS (
            SELECT pos, sid, value, lag(sid) OVER w AS prev_sid, lag(value) OVER w AS prev_value
            FROM samples WHERE status='ok' AND pos BETWEEN ? AND ?
            WINDOW w AS (ORDER BY pos)
        )
        SELECT prev_sid, sid FROM pairs WHERE prev_value <> value ORDER BY pos DESC
    """
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(pos INTEGER PRIMARY KEY, sid TEXT, status TEXT, value TEXT)")
        db.executemany("INSERT INTO samples VALUES (?, ?, ?, ?)",
                       ((i, r["snapshot_id"], r["status"], r["value"]) for i, r in enumerate(rows)))
        return (db.execute(statement, (0, len(rows) - 1)).fetchall(),
                db.execute(statement, (center - 1, center + 1)).fetchall())


def _retrieve(reader, case, **window):
    # A full ranking serves both the completeness check and all K-prefix measurements.
    query = Query(**case["target"], change=Change(case["key"]), top_k=len(case["rows"]), **window)
    start = perf_counter()
    report = search_report(reader, query)
    elapsed_ms = (perf_counter() - start) * 1000
    edges = [(hit["before"]["snapshot_id"], hit["after"]["snapshot_id"]) for hit in report["hits"]]
    return edges, report["stats"]["rounds"], elapsed_ms


def evaluate(reader, case):
    """Score one replay. Complete evidence requires both directed edges, not just a middle ID."""
    results = _context(reader, case)
    rows, i = case["rows"], case["center"]
    recent, sql_window = _sql_edges(rows, i)
    ranked, rounds, full_ms = _retrieve(reader, case)
    end = datetime.fromisoformat(rows[i + 1]["finished_at"]) + timedelta(microseconds=1)
    window, _, window_ms = _retrieve(reader, case, since=rows[i - 1]["finished_at"], until=end.isoformat())
    results.update(
        changes_ok=sorted(ranked) == sorted(recent),
        window_changes_ok=sorted(window) == sorted(sql_window),
        l4_rounds=rounds, l4_full_ms=full_ms, l4_window_ms=window_ms,
    )
    if case["label"] == "drop":
        a, b, c = (r["snapshot_id"] for r in rows[i - 1:i + 2])
        gold = {(a, b), (b, c)}
        for name, edges in (("recent", recent), ("l4", ranked),
                            ("sql_window", sql_window), ("l4_window", window)):
            for k in (1, 2, 3, 5):
                results[f"{name}_hit@{k}"] = gold.issubset(edges[:k])
    return results
