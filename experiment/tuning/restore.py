"""Recover the last measured foreground setting before a sampled change, without writing it."""

import json
import re
from functools import partial
from pathlib import Path

from interface import MemoryInterface, Tools
from interface.output import failure
from memory import MemoryReader

from .measure import FIELDS

KEYS = FIELDS[:2]


class _Table:
    def __init__(self, rows):
        self.rows = rows

    def for_question(self):
        return self

    def definitions(self):
        return [dict(name="recent_trials", description="Read prior settings, completion times, IDs and p99.",
                     parameters=dict(type="object", properties={}, required=[], additionalProperties=False))]

    def invoke(self, name, arguments):
        try:
            if name == "recent_trials" and json.loads(arguments) == {}:
                return dict(operation=name, status="ok", data=dict(items=self.rows), meta={}, error=None)
        except (ValueError, TypeError, RecursionError):
            pass
        return failure(name, "invalid_request")

    snapshot_ids = staticmethod(Tools.snapshot_ids)


def _grade(previous, current, given, answer, replies):
    match = re.fullmatch(r"FINAL=(\d{1,10}) +(\d{1,10}) +(\d{1,10}) +(\S+)", (answer or "").strip())
    quota, period, weight, sid = match.groups() if match else ("", "", "", "")
    guess = {"cpu.max": f"{quota} {period}", "cpu.weight": weight}
    old = previous.trial.settings
    seen = set(KEYS) if given else set()
    for reply in replies:
        data = reply.get("data") or {}
        for frame in Tools._nodes(data):
            if frame.get("snapshot_id") == previous.after:
                seen.update(k for k, v in frame.get("fields", {}).items() if "value" in v)
        for key, field in data.get("fields", {}).items():
            event = field.get("last_success") or {}
            if event.get("snapshot_id") == previous.after and "value" in event:
                seen.add(key)
    supported = sid == previous.after and seen.issuperset(KEYS)
    changed = all((curr != old[k]) == (curr != guess[k]) for k, curr in current.items())
    return dict(success=int(guess == old), changed=int(bool(match) and changed),
                cited=int(bool(sid) and sid != "NONE"), supported=int(supported),
                grounded=int(supported and guess == old), abstained=int((answer or "").strip() == "FINAL=UNKNOWN"))


def _question(service, reader, binding, times, samples, arm):
    previous, current = samples[-2:]
    current_id = current.before
    settings = current.trial.settings
    prompt = (
        f"{service} foreground cgroup at {times[current_id]}, snapshot {current_id}, "
        f"cpu.max={settings['cpu.max']}, cpu.weight={settings['cpu.weight']}. "
        "Restore the setting from the snapshot immediately BEFORE this one for a hypothetical rollback. "
        "Use linux.cgroup.cpu.max (quota period) and linux.cgroup.cpu.weight. "
        "Prior windows have start and end snapshots; cite the last end snapshot before the current frame. "
        "Reply only FINAL=quota period weight snapshot_id with the three original integers separated by "
        "spaces. If unknown use FINAL=UNKNOWN. Do not infer causality."
    )
    tools = None
    if arm in ("raw", "memory"):
        operations = ["get_history"]
        if arm == "memory":
            operations += ["get_context_at", "get_snapshot", "compare", "retrieve"]
        tools = Tools(MemoryInterface(reader, experiment=service, **binding, parameter_ids=KEYS,
                                      since=times[samples[0].before], until=times[current.after],
                                      operations=operations))
    elif arm in ("table", "given"):
        rows = [dict(snapshot_id=s.after, finished_at=times[s.after], p99_ms=s.trial.metrics["p99_ms"],
                     fields={k: dict(value=s.trial.settings[k.removeprefix("linux.cgroup.")]) for k in KEYS})
                for s in samples[:-1]]
        if arm == "given":
            prompt += "\nMost recent prior measurement: " + json.dumps(rows[-1], sort_keys=True)
        else:
            tools = _Table(rows)
    elif arm != "current":
        raise ValueError("unknown history arm")
    return prompt, tools, partial(_grade, previous, settings, arm == "given")


def build(folder, service, tables):
    """Take the first changed setting for each task with four prior windows in the same stream."""
    reader = MemoryReader(folder / "memory")
    frames = reader.list_snapshots(experiment=service)
    times = {f["snapshot_id"]: f["finished_at"] for f in frames}
    trials = [s for table in tables.values() for row in table.values() for s in row.samples]
    trials.sort(key=lambda s: times[s.before])
    if [sid for s in trials for sid in (s.before, s.after)] != list(times):
        raise ValueError("nonadjacent archive windows")
    ctx = reader.get_snapshot(trials[0].before)["context"]
    fg = next(r["target"] for r in ctx["records"] if Path(r["target"]["locator"]["path"]).name == "foreground")
    binding = dict(scope="cgroup", instance_id=fg["instance_id"],
                   host_id=ctx["observer"]["host_id"], boot_id=ctx["observer"]["boot_id"])
    questions = {}
    for i in range(4, len(trials)):
        t = trials[i].trial
        if t.workload not in questions and t.settings != trials[i - 1].trial.settings:
            questions[t.workload] = partial(_question, service, reader, binding, times, trials[i - 4:i + 1])
    if questions.keys() != tables.keys():
        raise ValueError("missing change case")
    return questions
