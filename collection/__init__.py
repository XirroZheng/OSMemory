"""Discover and read Linux parameters. Neither operation publishes a snapshot."""
from dataclasses import dataclass, field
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

    def __post_init__(self):
        if set(self.sources) - set(SOURCES):
            raise ValueError("unknown source")
        if self.discovery not in ("periodic", "once", "off"):
            raise ValueError("discovery must be periodic, once or off")
        for items in (self.ids, self.include_prefixes, self.exclude_prefixes, self.node_collectors):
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
