"""Shared Context model: data structures, parameter identity and consistency checks.

No dependencies on collection, snapshots or history storage.
"""
import math
from collections.abc import Iterator
from datetime import datetime
from typing import Literal, NotRequired, TypedDict
from uuid import UUID


class Observer(TypedDict):
    host_id: str
    boot_id: str


class Instance(TypedDict):
    scope: str
    instance_id: str
    locator: dict


class Target(Observer, Instance):
    pass


class Source(TypedDict):
    reader: str
    locator: str
    field: NotRequired[str]
    unit: NotRequired[str]


class _Observation(TypedDict):
    parameter_id: str
    target: Target
    source: Source
    observed_at: str
    monotonic_ns: int


class Reading(_Observation):
    status: Literal["ok"]
    value: object


class ReadError(_Observation):
    status: Literal["read_error"]
    error: str


class Skipped(TypedDict):
    parameter_id: str
    scope: str
    reason: str
    instance_id: NotRequired[str]


class Selection(TypedDict):
    mode: Literal["dynamic", "explicit"]
    requested_ids: list[str]
    resolved_ids: dict[str, str]
    sources: list[str]
    selectors: dict
    discovered_ids: list[str]


class Context(TypedDict):
    observer: Observer
    records: list[Reading | ReadError]
    skipped: list[Skipped]
    issues: dict[str, str]
    status: Literal["complete", "partial"]
    selection: Selection
    started_at: str
    finished_at: str


def instance(scope: str, instance_id: str, locator: dict | None = None) -> Instance:
    return Instance(scope=scope, instance_id=instance_id, locator=locator or {})


def source(reader: str, locator, field: str | None = None, unit: str | None = None) -> Source:
    result = Source(reader=reader, locator=str(locator))
    if field:
        result["field"] = field
    if unit:
        result["unit"] = unit
    return result


def timestamp(text):
    """Require an offset, leaving the supplied timestamp unchanged in the context."""
    if not _text(text):
        raise ValueError("timestamp must be a nonempty string")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError("timestamp requires a UTC offset")
    return dt


def observation_key(row: Reading | ReadError):
    """Identify a parameter within one boot independently of its reader or sample time."""
    t = row["target"]
    return row["parameter_id"], t["host_id"], t["boot_id"], t["scope"], t["instance_id"]


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def check_ids(*values):
    if not all(map(_text, values)):
        raise ValueError("identifiers must be nonempty strings")


def parameter_ids(values, *, allow_empty=False):
    """Normalize one ID or a sequence of IDs without changing selection order."""
    if isinstance(values, str):
        values = (values,)
    elif isinstance(values, Iterator):
        values = tuple(values)
    if not isinstance(values, (list, tuple)) or (not values and not allow_empty):
        raise ValueError("expected a sequence of parameter IDs")
    check_ids(*values)
    return tuple(dict.fromkeys(values))


def time_bounds(since, until):
    start = timestamp(since) if since is not None else None
    end = timestamp(until) if until is not None else None
    if start is not None and end is not None and start >= end:
        raise ValueError("since must be earlier than until")
    return start, end


def _check_value(value):
    if value is None or (type(value) is float and not math.isfinite(value)):
        raise ValueError("invalid value")


def observation(observer: Observer, parameter_id: str, instance: Instance, source: Source,
                when: dict, value, error) -> Reading | ReadError:
    """Represent one fresh sample without interpreting its value."""
    target = Target(host_id=observer["host_id"], boot_id=observer["boot_id"],
                    scope=instance["scope"], instance_id=instance["instance_id"], locator=instance["locator"])
    if error is None:
        return Reading(parameter_id=parameter_id, target=target, source=source, observed_at=when["observed_at"],
                       monotonic_ns=when["monotonic_ns"], status="ok", value=value)
    if value is not None:
        raise ValueError("a failed reading cannot contain a value")
    return ReadError(parameter_id=parameter_id, target=target, source=source, observed_at=when["observed_at"],
                     monotonic_ns=when["monotonic_ns"], status="read_error", error=error)


def _check_row(row, observer):
    if not isinstance(row, dict) or not _text(row.get("parameter_id")):
        raise ValueError("invalid parameter ID")
    if row.get("status") == "ok" and row.keys() == Reading.__required_keys__:
        _check_value(row["value"])
    elif row.get("status") == "read_error" and row.keys() == ReadError.__required_keys__:
        if not _text(row["error"]):
            raise ValueError("invalid read error")
    else:
        raise ValueError("invalid observation fields or status")
    timestamp(row["observed_at"])
    if type(row["monotonic_ns"]) is not int or row["monotonic_ns"] < 0:
        raise ValueError("invalid monotonic timestamp")
    target, source = row["target"], row["source"]
    if (not isinstance(target, dict) or target.keys() != Target.__required_keys__
            or not _text(target["scope"]) or not _text(target["instance_id"])
            or not observer.items() <= target.items() or not isinstance(target["locator"], dict)):
        raise ValueError("invalid target or observer mismatch")
    if (not isinstance(source, dict) or not Source.__required_keys__ <= source.keys()
            or not source.keys() <= Source.__annotations__.keys()
            or not _text(source["reader"]) or not _text(source["locator"])
            or not all(isinstance(v, str) for v in source.values())):
        raise ValueError("invalid parameter source")


def _check_selection(selection, covered, observed):
    if not isinstance(selection, dict) or selection.keys() != Selection.__required_keys__:
        raise ValueError("invalid selection")
    for key in ("requested_ids", "sources", "discovered_ids"):
        values = selection[key]
        if not isinstance(values, list) or not all(map(_text, values)) or len(values) != len(set(values)):
            raise ValueError(f"invalid selection {key}")
    requested = selection["requested_ids"]
    resolved = selection["resolved_ids"]
    discovered = set(selection["discovered_ids"])
    if (not isinstance(selection["selectors"], dict)
            or not isinstance(resolved, dict) or resolved.keys() != set(requested)
            or not all(map(_text, resolved.values()))
            or selection["mode"] != ("explicit" if requested else "dynamic")
            or not observed <= discovered <= covered
            or (set(resolved.values()) if requested else discovered) != covered):
        raise ValueError("selection disagrees with observations")


def _check_targets(selection, seen):
    """Validate declared multi-target scopes against this round's observation keys."""
    selectors = selection["selectors"]
    for name, targets in selectors.items():
        if not isinstance(name, str) or not name.endswith("_targets"):
            continue
        scope = name.removesuffix("_targets")
        if not isinstance(targets, list) or not all(isinstance(t, dict) for t in targets):
            raise ValueError(f"invalid {scope} targets")
        identities = [t.get("instance_id") for t in targets]
        check_ids(scope, *identities)
        expected = set(identities)
        if len(expected) != len(identities):
            raise ValueError(f"duplicate {scope} target")
        observed = {}
        for key, _, _, actual, instance_id in seen:
            if actual != scope:
                if key.startswith(f"linux.{scope}."):
                    raise ValueError(f"wrong target scope for {key}")
                continue
            if instance_id not in expected:
                raise ValueError(f"observation outside selected {scope} targets")
            observed.setdefault(key, set()).add(instance_id)
        if selectors.get(f"{scope}_fields_per_target") is True:
            continue
        for key in observed.keys() & selection["resolved_ids"].values():
            if observed[key] != expected:
                raise ValueError(f"incomplete {scope} target coverage: {key}")


def context(observer: Observer, records: list[Reading | ReadError], skipped: list[Skipped],
            issues: dict[str, str], *, selection: Selection, started_at: str, finished_at: str) -> Context:
    """Check the complete round, including interactions between records and skipped requests."""
    if (not isinstance(observer, dict) or observer.keys() != Observer.__required_keys__
            or not _text(observer["host_id"]) or not _text(observer["boot_id"])
            or str(UUID(observer["boot_id"])) != observer["boot_id"]):
        raise ValueError("invalid observer identity")
    if (not isinstance(records, list) or not isinstance(skipped, list) or not isinstance(issues, dict)
            or any(not _text(k) or not isinstance(v, str) for k, v in issues.items())):
        raise ValueError("invalid observation context")
    if timestamp(started_at) > timestamp(finished_at):
        raise ValueError("invalid sampling interval")
    missing, seen = set(), set()
    for item in skipped:
        if (not isinstance(item, dict) or not Skipped.__required_keys__ <= item.keys()
                or not item.keys() <= Skipped.__annotations__.keys()
                or not all(map(_text, item.values())) or item["parameter_id"] in missing):
            raise ValueError("invalid or duplicate skip")
        missing.add(item["parameter_id"])
    partial = bool(skipped or issues or not records)
    observed = set()
    for row in records:
        _check_row(row, observer)
        key = observation_key(row)
        if key in seen or key[0] in missing:
            raise ValueError(f"duplicate or skipped reading for {key[0]}")
        seen.add(key)
        observed.add(key[0])
        partial |= row["status"] == "read_error"
    _check_selection(selection, observed | missing, observed)
    _check_targets(selection, seen)
    return Context(observer=observer, records=records, skipped=skipped, issues=issues,
                   selection=selection, started_at=started_at, finished_at=finished_at,
                   status="partial" if partial else "complete")


def check_context(value):
    """Validate a complete round supplied by a caller or restored from storage."""
    if not isinstance(value, dict) or value.keys() != Context.__required_keys__:
        raise ValueError("invalid context fields")
    checked = context(**{key: item for key, item in value.items() if key != "status"})
    if value["status"] != checked["status"]:
        raise ValueError("context status disagrees with observations")
