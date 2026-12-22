"""Model-facing descriptions and JSON dispatch for an existing MemoryInterface binding."""
from copy import deepcopy
from inspect import Parameter, signature
import json

from .api import _OPERATIONS
from .output import failure


_DESCRIPTIONS = {
    "discover_parameters": "List available canonical IDs on the bound live target. Filter by prefix.",
    "observe": "Read fresh values once. No snapshot is saved. A missing field is not a zero.",
    "list_snapshots": "List retained rounds in completion order. Use the IDs to read or compare evidence.",
    "get_snapshot": "Read exact fields at one snapshot. Missing values are not filled from older rounds.",
    "get_history": "Read a time series for selected fields, including missing and failed rounds.",
    "get_context_at": "Restore context at a time. Check coverage and age_seconds before using last_success.",
    "compare": "Compare selected fields in two known snapshots. Check each field for comparability.",
    "retrieve": "Rank historical states or changes. Use frame.snapshot_id or before/after.snapshot_id "
                "to examine hits. Ranking is based on exact matches and coverage, not causality.",
}


def _object(properties, required=()):
    return dict(type="object", properties=properties, required=list(required), additionalProperties=False)


def _properties(session, live):
    limits = session.limits
    text = {"type": "string"}
    key = dict(text, description="Canonical parameter ID.")
    if len(session.allowed) <= 12:
        key["enum"] = sorted(session.allowed)
    ids = dict(type="array", items=key, maxItems=limits.max_parameters)
    cursor = _object({"after": dict(type="array", items=text), "tag": text}, ("after", "tag"))
    cursor["description"] = "Copy meta.next_cursor verbatim and keep all other arguments unchanged."
    kinds = ["snapshot", "current"] if live else ["snapshot"]
    reference = _object({"kind": dict(text, enum=kinds), "snapshot_id": text}, ("kind",))
    reference["description"] = "Omit for no reference. Only snapshot requires snapshot_id. Searches older rounds."
    scalar = [text, {"type": "number"}, {"type": "boolean"}]
    raw = {"anyOf": [*scalar, {"type": "array", "items": {"anyOf": scalar}},
                     {"type": "object", "properties": {}, "additionalProperties": True}],
           "description": "Exact raw value, preserving the original JSON type."}
    return {
        "parameter_ids": dict(ids, minItems=1),
        "prefix": text, "cursor": cursor,
        "since": dict(text, description="Inclusive completion time in ISO 8601 with offset."),
        "until": dict(text, description="Exclusive completion time in ISO 8601 with offset."),
        "at": dict(text, description="ISO 8601 timestamp with offset."),
        "snapshot_id": text, "before": text, "after": text,
        "anchor_id": dict(text, description="Snapshot with completion time equal to at."),
        "reference": reference,
        "change": _object({"parameter_id": key, "before_value": raw, "after_value": raw}, ("parameter_id",)),
        "top_k": dict(type="integer", minimum=1, maximum=min(limits.max_top_k, limits.max_records)),
        "required_ids": dict(ids, description="Fields required to have successful readings at both endpoints."),
        "values": dict(type="object", additionalProperties=raw,
                       description="Canonical IDs to exact raw values at the state or after endpoint."),
        "min_matches": dict(type="integer", minimum=0, description="Positive values require a reference."),
        "min_coverage": dict(type="number", minimum=0, maximum=1),
        "allow_gaps": dict(type="boolean", description="Change queries only."),
        "max_gap_seconds": dict(type="number", minimum=0, description="Change queries only."),
    }


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON property")
    return result


class Tools:
    """Publish only callable operations. The host must retain this binding across pages."""
    def __init__(self, session):
        self._session = session
        self._boots = {}
        allowed = session.operations
        if not session.sources:
            allowed = allowed - {"observe", "discover_parameters"}
        properties = _properties(session, "observe" in allowed)
        self._definitions = {}
        for name, action in _OPERATIONS.items():
            if name in allowed:
                params = list(signature(action).parameters.values())[1:]
                schema = _object({p.name: properties[p.name] for p in params},
                                 (p.name for p in params if p.default is Parameter.empty))
                self._definitions[name] = dict(name=name, description=_DESCRIPTIONS[name], parameters=schema)

    def for_question(self):
        """Reuse the authorization scope, with a fresh set of anonymized boot labels."""
        return Tools(self._session)

    def definitions(self):
        return deepcopy(list(self._definitions.values()))

    def invoke(self, name, arguments):
        """Only arguments in the advertised operation are accepted. Never expose host selectors."""
        if not isinstance(name, str) or name not in self._definitions:
            return failure(None, "unavailable")
        try:
            if isinstance(arguments, str):
                arguments = json.loads(arguments, object_pairs_hook=_unique)
            schema = self._definitions[name]["parameters"]
            if not isinstance(arguments, dict) or arguments.keys() - schema["properties"].keys():
                return failure(name, "invalid_request")
        except (ValueError, RecursionError):
            return failure(name, "invalid_request")
        reply = self._session.call({"operation": name, "arguments": arguments})
        if reply["status"] != "error":
            self._minimize(reply)
        return reply

    @staticmethod
    def _nodes(data):
        """Known evidence locations only. Raw parameter values may themselves contain arbitrary JSON."""
        yield data
        for key in ("anchor", "before", "after"):
            if key in data and data[key]:
                yield data[key]
        yield from data.get("items", ())
        for hit in data.get("hits", ()):
            for key in ("frame", "before", "after"):
                if key in hit:
                    yield hit[key]
        for field in data.get("fields", {}).values():
            for key in ("latest_attempt", "last_success", "latest_failure_since_success"):
                if field.get(key):
                    yield field[key]

    @classmethod
    def snapshot_ids(cls, reply):
        """List evidence returned to the caller, not IDs invented in the model's answer."""
        nodes = cls._nodes(reply["data"] or {})
        return list(dict.fromkeys(node["snapshot_id"] for node in nodes if "snapshot_id" in node))

    def _minimize(self, reply):
        """All tools share one bound target. Keep boot equality without exporting machine identifiers."""
        data, meta = reply["data"], reply["meta"]
        for obj in (meta, data):
            if "target" in obj:
                obj["target"] = {"scope": obj["target"]["scope"], "boot_id": obj["target"].get("boot_id")}
        for node in (meta["target"], data.get("target"), *self._nodes(data)):
            if node and node.get("boot_id"):
                node["boot_id"] = self._boots.setdefault(node["boot_id"], f"boot-{len(self._boots) + 1}")
