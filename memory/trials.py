"""One completed benchmark window, anchored to two verified L3 snapshots."""

import math
from dataclasses import asdict, dataclass

import model
from snapshot import log
from snapshot import store as snapshots

from . import index
from .manager import _publish


@dataclass(frozen=True)
class Trial:
    trial_id: str
    workload: str
    objective: str
    block: int
    features: dict
    settings: dict
    metrics: dict

    def __post_init__(self):
        model.check_ids(self.trial_id, self.workload, self.objective)
        if type(self.block) is not int or self.block < 0:
            raise ValueError("invalid trial block")
        for fields in (self.features, self.settings, self.metrics):
            if not isinstance(fields, dict) or not fields:
                raise ValueError("missing trial fields")
            model.check_ids(*fields)
            for value in fields.values():
                if fields is not self.metrics and isinstance(value, (str, bool)):
                    continue
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError("expected finite trial values")


@dataclass(frozen=True)
class ArchivedTrial:
    trial: Trial
    before: str
    after: str


def record_trial(before, after, trial: Trial, *, root, experiment):
    """Only the final frame publishes a result. An interrupted write leaves at most a pre-frame."""
    if before["observer"] != after["observer"]:
        raise ValueError("trial crosses hosts or boots")
    if model.timestamp(before["finished_at"]) >= model.timestamp(after["started_at"]):
        raise ValueError("invalid trial window")
    data = asdict(trial)
    Trial(**data)
    first = snapshots.prepare(before, experiment, {"trial": trial.trial_id, "edge": "pre"})
    pre = first[0]["snapshot_id"]
    last = snapshots.prepare(
        after, experiment, {"trial": trial.trial_id, "edge": "post", "before": pre, "result": data}
    )
    # Exclude retention while the starting frame is still unreferenced.
    with log.open_log(root, write=True, create=True) as journal:
        _publish(journal, first)
        post, _ = _publish(journal, last)
    return pre, post


def read_trials(root, *, experiment, workloads, objective):
    """Expose only explicitly requested source tasks. Never infer pairs from adjacency."""
    model.check_ids(experiment, objective)
    wanted = set(model.parameter_ids(workloads))
    results = []
    seen = set()
    with log.open_log(root) as journal:
        rows = {r["snapshot_id"]: r for r in index.rows(journal, experiment=experiment)}
        for sid, row in rows.items():
            ref = row.get("trial")
            if not ref or ref["workload"] not in wanted or ref["objective"] != objective:
                continue
            info = index.read(journal, row).manifest["collection"]
            if index.trial_reference(info) != ref:
                raise ValueError("trial and index disagree")
            trial = Trial(**info["result"])
            if trial.trial_id in seen:
                raise ValueError("duplicate trial ID")
            seen.add(trial.trial_id)
            pre = rows.get(info["before"])
            if (
                not pre
                or pre["host_id"] != row["host_id"]
                or pre["boot_id"] != row["boot_id"]
                or pre["finished_at"] >= row["started_at"]
            ):
                raise ValueError("missing or mismatched trial endpoint")
            start = index.read(journal, pre).manifest["collection"]
            if (
                start.get("edge") != "pre"
                or start.get("trial") != trial.trial_id
                or info.get("trial") != trial.trial_id
            ):
                raise ValueError("trial identity mismatch")
            results.append(ArchivedTrial(trial, info["before"], sid))
    return results
