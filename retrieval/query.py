"""Data-only search conditions over canonical parameter IDs and one explicit target."""
from dataclasses import dataclass, field
from math import isfinite

import model


def _number(value):
    return type(value) is int or (type(value) is float and isfinite(value))


@dataclass(frozen=True)
class Change:
    parameter_id: str
    before_value: object = None
    after_value: object = None

    def __post_init__(self):
        model.check_ids(self.parameter_id)


@dataclass(frozen=True, kw_only=True)
class Query:
    experiment: str
    host_id: str
    scope: str
    instance_id: str
    parameter_ids: tuple[str, ...] = ()
    boot_id: str | None = None
    since: str | None = None
    until: str | None = None
    values: dict = field(default_factory=dict)
    change: Change | None = None
    reference: model.Context | None = None
    reference_snapshot_id: str | None = None
    required_ids: tuple[str, ...] = ()
    min_matches: int = 0
    min_coverage: float = 0.0
    allow_gaps: bool = True
    max_gap_seconds: float | None = None
    top_k: int = 5
    include_context: bool = False

    def __post_init__(self):
        model.check_ids(self.experiment, self.host_id, self.scope, self.instance_id)
        if self.boot_id is not None:
            model.check_ids(self.boot_id)
        if type(self.top_k) is not int or self.top_k < 1:
            raise ValueError("top_k must be a positive integer")
        if not _number(self.min_coverage) or not 0 <= self.min_coverage <= 1:
            raise ValueError("min_coverage must be between 0 and 1")
        if self.change is not None and not isinstance(self.change, Change):
            raise ValueError("change must be a Change")
        if type(self.allow_gaps) is not bool or type(self.include_context) is not bool:
            raise ValueError("allow_gaps and include_context must be boolean")
        if self.max_gap_seconds is not None and (not _number(self.max_gap_seconds) or self.max_gap_seconds < 0):
            raise ValueError("max_gap_seconds must be finite and nonnegative")
        if self.change is None and (not self.allow_gaps or self.max_gap_seconds is not None):
            raise ValueError("gap constraints require a change query")
        if not isinstance(self.values, dict) or any(v is None for v in self.values.values()):
            raise ValueError("values must map parameter IDs to non-null raw values")
        if self.reference_snapshot_id is not None:
            model.check_ids(self.reference_snapshot_id)
            if self.reference is not None:
                raise ValueError("use one reference Context or one reference_snapshot_id")
        if type(self.min_matches) is not int or self.min_matches < 0:
            raise ValueError("min_matches must be a nonnegative integer")
        if self.min_matches and self.reference is None and self.reference_snapshot_id is None:
            raise ValueError("min_matches requires a reference")
        if self.reference is not None:
            model.check_context(self.reference)
        required = model.parameter_ids(self.required_ids, allow_empty=True)
        object.__setattr__(self, "required_ids", required)
        keys = [*model.parameter_ids(self.parameter_ids, allow_empty=True), *required, *self.values]
        if self.change:
            key = self.change.parameter_id
            after = self.change.after_value
            if key in self.values and after is not None:
                if type(self.values[key]) is not type(after) or self.values[key] != after:
                    raise ValueError("change.after_value conflicts with the required value")
            keys.append(key)
        if not keys and self.reference is not None:
            keys = list(self._target_readings())
        object.__setattr__(self, "parameter_ids", model.parameter_ids(keys))
        if self.reference is not None:
            observer = self.reference["observer"]
            if self.host_id != observer["host_id"] or self.boot_id not in (None, observer["boot_id"]):
                raise ValueError("reference must belong to the requested host and boot")
            object.__setattr__(self, "boot_id", observer["boot_id"])
            object.__setattr__(self, "until", self.reference_end(self.reference["finished_at"]))
        model.time_bounds(self.since, self.until)

    def reference_end(self, finished_at):
        """The reference itself and later rounds must not become historical matches."""
        if self.until is not None and model.timestamp(self.until) < model.timestamp(finished_at):
            return self.until
        return finished_at

    def _target_readings(self):
        return {r["parameter_id"]: r for r in self.reference["records"]
                if r["status"] == "ok" and r["target"]["scope"] == self.scope
                and r["target"]["instance_id"] == self.instance_id}

    def reference_rows(self):
        if self.reference is None:
            return {}
        keys = set(self.parameter_ids)
        rows = {key: row for key, row in self._target_readings().items() if key in keys}
        if not rows:
            raise ValueError("reference has no successful reading for this target and selection")
        return rows
