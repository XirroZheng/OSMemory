"""Discover and read Linux parameters. Neither operation publishes a snapshot."""
from dataclasses import dataclass, field
import math
from pathlib import Path

from . import engine

SOURCES = ("sysctl", "cgroup", "sysfs", "procfs", "syscall", "ethtool", "pcp", "node")


@dataclass(frozen=True)
class Options:
    ids: tuple = ()
    sources: tuple = ()
    host_id: str | None = None
    cgroup: Path | None = None
    device: str | None = None
    data_path: Path = Path("/")
    interface: str | None = None
    tid: int | None = None
    labels: dict = field(default_factory=dict)
    node_collectors: tuple = ()
    discovery: str = "periodic"
    include_prefixes: tuple = ()
    exclude_prefixes: tuple = ()
    cgroups: tuple = ()
    active_cgroups: Path | None = None
    cgroup_match: tuple = ()
    cgroup_depth: int | None = None
    cgroup_limit: int | None = None
    cgroup_refresh_every: float | None = None

    @property
    def cgroup_paths(self):
        paths = ((self.cgroup,) if self.cgroup is not None else ()) + tuple(self.cgroups)
        return tuple(dict.fromkeys(Path(p) for p in paths))

    @property
    def read_sources(self):
        if not (self.sources or self.ids or self.include_prefixes) and (self.cgroup_paths or self.active_cgroups):
            return ("cgroup",)
        return self.sources

    def __post_init__(self):
        if set(self.sources) - set(SOURCES):
            raise ValueError("unknown source")
        if isinstance(self.cgroups, (str, Path)):
            raise ValueError("cgroups must be a sequence of paths")
        for p in (*self.cgroups, self.cgroup, self.active_cgroups):
            if p is not None and (not isinstance(p, (str, Path)) or not str(p).strip()):
                raise ValueError("expected nonempty cgroup paths")
        if self.cgroup_paths or self.active_cgroups:
            if (self.sources and "cgroup" not in self.sources) or self.labels:
                raise ValueError("cgroup targets require the native cgroup source without label filters")
        if self.active_cgroups is None:
            if self.cgroup_match or any(x is not None for x in
                                        (self.cgroup_depth, self.cgroup_limit, self.cgroup_refresh_every)):
                raise ValueError("cgroup scan settings require an active cgroup root")
        else:
            for name, default in (("cgroup_depth", 4), ("cgroup_limit", 32), ("cgroup_refresh_every", 30)):
                if getattr(self, name) is None:
                    object.__setattr__(self, name, default)
            if type(self.cgroup_depth) is not int or self.cgroup_depth < 0:
                raise ValueError("cgroup depth must be a nonnegative integer")
            if type(self.cgroup_limit) is not int or self.cgroup_limit < 1:
                raise ValueError("cgroup limit must be a positive integer")
            interval = self.cgroup_refresh_every
            if type(interval) not in (int, float) or not math.isfinite(interval) or interval < 0:
                raise ValueError("cgroup refresh interval must be finite and nonnegative")
        if self.discovery not in ("periodic", "once", "off"):
            raise ValueError("discovery must be periodic, once or off")
        for items in (self.ids, self.include_prefixes, self.exclude_prefixes, self.node_collectors, self.cgroup_match):
            if isinstance(items, str) or any(not isinstance(k, str) or not k.strip() for k in items):
                raise ValueError("expected nonempty IDs, prefixes or collector names")
        if self.discovery == "off":
            if not self.ids or self.include_prefixes or self.exclude_prefixes:
                raise ValueError("discovery off requires explicit IDs without prefix filters")
            if {"pcp", "node"}.intersection(self.sources) or self.node_collectors or self.labels:
                raise ValueError("discovery off supports native Linux readers only")
        if any(key.startswith(tuple(self.exclude_prefixes)) for key in self.ids):
            raise ValueError("an explicit ID is excluded by prefix")
        if self.tid is not None and not 1 <= self.tid <= 2147483647:
            raise ValueError("invalid thread ID")


def discover(*ids, **options):
    return engine.execute(Options(ids, **options), describe=True)


def prepare(*ids, refresh_every=engine.DEFAULT_REFRESH, **options):
    """Build a reusable sampler. Each call returns newly observed values."""
    selection = Options(ids, **options)
    plan = engine.ReadPlan(refresh_every)
    return lambda: engine.execute(selection, plan=plan)


def read(*ids, **options):
    return engine.execute(Options(ids, **options))
