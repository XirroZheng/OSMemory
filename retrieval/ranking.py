"""Hard eligibility rules and deterministic Top-K ordering shared by both search views."""
from heapq import nlargest

from .report import evidence


def _matches(frame, key, value):
    event = frame["fields"][key]
    if event["status"] != "ok":
        return False
    actual = event["observation"]["value"]
    return type(actual) is type(value) and actual == value


def _coverage(frame):
    fields = frame["fields"]
    return sum(event["status"] == "ok" for event in fields.values()) / len(fields)


def _rank(candidate, query, reference, compare):
    """Return ranking evidence or the first unmet condition."""
    if query.change:
        before, end = candidate["before"], candidate["after"]
        if not query.allow_gaps and candidate["intervening_rounds"]:
            return "gap"
        if query.max_gap_seconds is not None and candidate["elapsed_seconds"] > query.max_gap_seconds:
            return "elapsed"
        rule = query.change
        if rule.before_value is not None and not _matches(before, rule.parameter_id, rule.before_value):
            return "before_value"
        if rule.after_value is not None and not _matches(end, rule.parameter_id, rule.after_value):
            return "after_value"
        endpoints = (before, end)
    else:
        end = candidate["frame"]
        endpoints = (end,)

    if any(f["fields"][key]["status"] != "ok" for f in endpoints for key in query.required_ids):
        return "missing_required"
    coverage = min(map(_coverage, endpoints))
    if not coverage or coverage < query.min_coverage:
        return "coverage"
    if not all(_matches(end, k, value) for k, value in query.values.items()):
        return "values"

    comparable, matched = [], []
    for key, expected in reference.items():
        result = compare(expected, end["fields"][key]["observation"])
        if result in ("changed", "unchanged"):
            comparable.append(key)
            if result == "unchanged":
                matched.append(key)
    if reference and not comparable:
        return "no_comparable_fields"
    if len(matched) < query.min_matches:
        return "min_matches"
    return {"matched_ids": matched, "comparable_ids": comparable, "coverage": coverage,
            "finished_at": end["finished_at"], "snapshot_id": end["snapshot_id"]}


def _order(candidate):
    rank = candidate["ranking"]
    return (len(rank["matched_ids"]), len(rank["comparable_ids"]), rank["coverage"],
            -candidate.get("intervening_rounds", 0), -candidate.get("elapsed_seconds", 0),
            rank["finished_at"], rank["snapshot_id"])


def top_k(candidates, query, reference, compare, stats, *, compact):
    def eligible():
        for candidate in candidates:
            ranking = _rank(candidate, query, reference, compare)
            if isinstance(ranking, str):
                stats.excluded[ranking] += 1
                continue
            stats.eligible += 1
            candidate["ranking"] = ranking
            yield evidence(candidate) if compact else candidate

    return nlargest(query.top_k, eligible(), key=_order)
