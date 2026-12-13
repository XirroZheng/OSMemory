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

    def __post_init__(self):
        if set(self.sources) - set(SOURCES):
            raise ValueError("unknown source")
        if any(not isinstance(k, str) or not k.strip() for k in self.ids):
            raise ValueError("empty parameter ID")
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
