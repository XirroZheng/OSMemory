"""Schedule due groups once per tick, with bounded and continuous operation."""
from argparse import Namespace
from dataclasses import replace
from itertools import count
import math
import time
from uuid import uuid4

from .engine import DEFAULT_REFRESH, ReadPlan


def cadence_groups(ids, fast_ids=(), slow_ids=()):
    fast, slow, selected = set(fast_ids), set(slow_ids), set(ids)
    if fast & slow:
        raise ValueError("a parameter cannot use both cadences")
    if (fast | slow) - selected:
        raise ValueError("cadence overrides must refer to selected IDs")
    if not selected:
        return {"fast": set()}  # An empty selection samples every available parameter.
    return {k: v for k, v in {"fast": selected - slow, "slow": slow}.items() if v}


def rounds(groups, periods, limit, *, clock=time.monotonic_ns, sleep=time.sleep, stopped=lambda: False):
    if limit is not None and limit < 1:
        raise ValueError("round count must be positive")
    if not groups:
        raise ValueError("schedule has no selected parameters")
    for g in groups:
        if not math.isfinite(periods[g]) or periods[g] < 1e-9:
            raise ValueError("cadence must be a finite positive duration of at least one nanosecond")
    step = {g: round(periods[g] * 1e9) for g in groups}
    origin = clock()
    due = dict.fromkeys(groups, origin)
    skipped = dict.fromkeys(groups, 0)
    for index in count(1) if limit is None else range(1, limit + 1):
        now = clock()
        while not stopped() and now < min(due.values()):
            sleep((min(due.values()) - now) / 1e9)
            now = clock()
        if stopped():
            return
        ready = [g for g in groups if due[g] <= now]
        deadlines, misses = {}, {}
        for g in ready:
            late_ticks = (now - due[g]) // step[g]
            due[g] += late_ticks * step[g]
            deadlines[g] = due[g] - origin
            misses[g] = skipped[g] + late_ticks
        yield index, ready, deadlines, misses
        # The caller has finished this capture. Skip any expired ticks already covered
        # by work for the same group. Other due groups still get their next turn.
        end = clock()
        for g in ready:
            due[g] += step[g]
            skipped[g] = max(0, (end - due[g] + step[g] - 1) // step[g])
            due[g] += skipped[g] * step[g]


def watch(args, publish, *, clock=time.monotonic_ns, sleep=time.sleep, stopped=lambda: False):
    groups = cadence_groups(args.options.ids, args.fast_id, args.slow_id)
    periods = {"fast": args.fast_every, "slow": args.slow_every}
    run_id, partial = str(uuid4()), False
    plan = ReadPlan(getattr(args, "refresh_every", DEFAULT_REFRESH))
    for index, ready, deadlines, missed in rounds(groups, periods, args.rounds, clock=clock, sleep=sleep, stopped=stopped):
        ids = tuple(sorted(set().union(*(groups[g] for g in ready))))
        batch = Namespace(**vars(args))
        batch.plan = plan
        batch.options = replace(args.options, ids=ids)
        info = {"mode": "pull", "trigger": "timer", "run_id": run_id, "round": index,
                "due_groups": ready, "cadence_seconds": {g: periods[g] for g in groups},
                "scheduled_offset_ns": deadlines, "missed_ticks": missed,
                "fast_ids": args.fast_id, "slow_ids": args.slow_id}
        code = publish(batch, collection_info=info)
        partial = bool(code) or partial
    return int(partial)
