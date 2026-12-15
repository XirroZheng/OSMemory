"""Schedule due groups once per tick, with bounded and continuous operation."""
from argparse import Namespace
from dataclasses import dataclass, replace
from itertools import count
import math
from threading import TIMEOUT_MAX
import time
from uuid import uuid4

from collection.engine import DEFAULT_REFRESH, ReadPlan


def cadence_groups(ids, fast_ids=(), slow_ids=()):
    fast, slow, selected = set(fast_ids), set(slow_ids), set(ids)
    if fast & slow:
        raise ValueError("a parameter cannot use both cadences")
    if (fast | slow) - selected:
        raise ValueError("cadence overrides must refer to selected IDs")
    if not selected:
        return {"fast": set()}  # An empty selection samples every available parameter.
    return {k: v for k, v in {"fast": selected - slow, "slow": slow}.items() if v}


@dataclass(frozen=True)
class Group:
    name: str
    every: float | None  # None means once on the first unpaused tick.
    ids: tuple = ()
    prefixes: tuple = ()


def strings(table, key):
    values = table.get(key, [])
    if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError(f"{key} must be an array of nonempty strings")
    return tuple(values)


def load_groups(args):
    try:
        import tomllib
    except ImportError as exc:
        raise ValueError("--config requires Python 3.11 or later") from exc

    with args.config.open("rb") as stream:
        data = tomllib.load(stream)
    extra = data.keys() - {"sources", "discovery", "refresh_every", "node_collectors", "exclude_prefixes",
                           "group", "cgroup"}
    if extra:
        raise ValueError(f"unknown sampling settings: {sorted(extra)}")
    sources = strings(data, "sources")
    if not sources or not isinstance(data.get("group"), list) or not data["group"]:
        raise ValueError("sampling config requires sources and at least one [[group]]")
    if "cgroup" in data:
        cfg = data["cgroup"]
        if not isinstance(cfg, dict) or cfg.keys() - {"paths", "active_root", "match", "depth", "limit", "refresh_every"}:
            raise ValueError("invalid [cgroup] settings")
        if args.cgroups or args.active_cgroups:
            raise ValueError("choose cgroup targets either in TOML or on the command line")
        paths = strings(cfg, "paths")
        if not paths and not cfg.get("active_root"):
            raise ValueError("[cgroup] requires paths or active_root")
        args.options = replace(args.options, cgroups=paths, active_cgroups=cfg.get("active_root"),
                               cgroup_match=strings(cfg, "match"), cgroup_depth=cfg.get("depth"),
                               cgroup_limit=cfg.get("limit"), cgroup_refresh_every=cfg.get("refresh_every"))
    groups = []
    names, ids, prefixes = set(), set(), set()
    for item in data["group"]:
        if not isinstance(item, dict) or item.keys() - {"name", "every", "ids", "prefixes"}:
            raise ValueError("expected a group with name, every, ids or prefixes")
        name, every = item.get("name"), item.get("every")
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError("expected a unique, nonempty group name")
        if every != "once" and type(every) not in (int, float):
            raise ValueError(f"{name}: every must be seconds or 'once'")
        keys, scopes = strings(item, "ids"), strings(item, "prefixes")
        if not keys and not scopes:
            raise ValueError(f"{name}: expected ids or prefixes")
        if (ids.intersection(keys) or any(k.startswith(tuple(prefixes)) for k in keys)
                or any(k.startswith(scopes) for k in ids)
                or any(p.startswith(q) or q.startswith(p) for p in prefixes for q in scopes)):
            raise ValueError(f"{name}: overlapping group selections")
        names.add(name)
        ids.update(keys)
        prefixes.update(scopes)
        groups.append(Group(name, None if every == "once" else every, keys, scopes))
    args.options = replace(args.options, ids=tuple(sorted(ids)), sources=sources,
                           include_prefixes=tuple(sorted(prefixes)), exclude_prefixes=strings(data, "exclude_prefixes"),
                           node_collectors=strings(data, "node_collectors"), discovery=data.get("discovery", "periodic"))
    args.refresh_every = data.get("refresh_every")
    return groups


def configure(args):
    """Validate the entire policy before acquiring a watch lock or opening the archive."""
    if args.config:
        if (args.ids or args.sources or args.discovery or args.node_collector or args.all
                or args.include_prefix or args.exclude_prefix or args.fast_id or args.slow_id
                or any(v is not None for v in (args.fast_every, args.slow_every, args.refresh_every))):
            raise ValueError("--config owns selection and timing; only pass target and storage options")
        args.groups = load_groups(args)
    else:
        scoped = args.ids or args.sources or args.include_prefix or args.cgroups or args.active_cgroups
        if args.all and scoped:
            raise ValueError("--all conflicts with a sampling scope")
        if args.continuous and not (scoped or args.all):
            raise ValueError("continuous watch requires a scope (--config, --source, --id, --include-prefix, --cgroup, --active-cgroups) or --all")
        if args.include_prefix and args.slow_id:
            raise ValueError("use --config to schedule prefixes and slow IDs together")
        periods = {"fast": 30 if args.fast_every is None else args.fast_every,
                   "slow": 300 if args.slow_every is None else args.slow_every}
        selected = cadence_groups(args.ids, args.fast_id, args.slow_id)
        args.groups = [Group(g, periods[g], tuple(sorted(ids)), args.options.include_prefixes)
                       for g, ids in selected.items()]
    if args.refresh_every is not None:
        if args.options.discovery != "periodic" or type(args.refresh_every) not in (float, int):
            raise ValueError("refresh_every requires periodic discovery and a numeric duration")
    else:
        args.refresh_every = DEFAULT_REFRESH
    if not any(g.every is not None for g in args.groups):
        raise ValueError("watch requires a periodic group; use capture for one-shot collection")
    for group in args.groups:
        if group.every is not None:
            validate_period(group.every)
    if not math.isfinite(args.refresh_every) or args.refresh_every < 0:
        raise ValueError("refresh interval must be finite and nonnegative")


def validate_period(seconds):
    if not 1e-9 <= seconds <= TIMEOUT_MAX:
        raise ValueError("cadence must be a finite duration from one nanosecond to the system timeout limit")


def rounds(groups, periods, limit, *, clock=time.monotonic_ns, sleep=time.sleep, stopped=lambda: False):
    if limit is not None and limit < 1:
        raise ValueError("round count must be positive")
    if not groups:
        raise ValueError("schedule has no selected parameters")
    for g in groups:
        validate_period(periods[g])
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
    groups = {g.name: g for g in args.groups}
    periods = {g.name: g.every for g in args.groups}
    periodic = [name for name, seconds in periods.items() if seconds is not None]
    pending = [name for name, seconds in periods.items() if seconds is None]
    run_id, partial = str(uuid4()), False
    plan = ReadPlan(args.refresh_every)
    ticks = rounds(periodic, periods, args.rounds, clock=clock, sleep=sleep, stopped=stopped)
    for index, ready, deadlines, missed in ticks:
        due = ready + pending
        ids = tuple(k for name in due for k in groups[name].ids)
        prefixes = tuple(p for name in due for p in groups[name].prefixes)
        batch = Namespace(**vars(args))
        batch.plan = plan
        batch.options = replace(args.options, ids=ids, include_prefixes=prefixes)
        info = {"mode": "pull", "trigger": "timer", "run_id": run_id, "round": index,
                "due_groups": due, "cadence_seconds": periods, "scheduled_offset_ns": deadlines,
                "missed_ticks": missed,
                "refresh_every": plan.refresh_every if args.options.discovery == "periodic" else None}
        if not args.config:
            info.update(fast_ids=args.fast_id, slow_ids=args.slow_id)
        code = publish(batch, collection_info=info)
        if code is not None:
            pending.clear()
            partial = bool(code) or partial
    return int(partial)
