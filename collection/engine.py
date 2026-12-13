"""Discover and sample Linux parameters with a fresh read cache per round."""
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import math
from pathlib import Path
import re
import time

import model
from . import targets


def stamp():
    return {"observed_at": datetime.now(timezone.utc).isoformat(), "monotonic_ns": time.monotonic_ns()}


def observer_identity(host_id) -> model.Observer:
    if not host_id:
        machine = Path("/etc/machine-id").read_text().strip()
        if not re.fullmatch(r"[0-9a-f]{32}", machine):
            raise ValueError("provide --host-id when machine-id is unavailable")
        host_id = hashlib.sha256(f"osmem:{machine}".encode()).hexdigest()
    return model.Observer(host_id=host_id, boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip())


DEFAULT_REFRESH = 300


class ReadPlan:
    """Reusable discovery metadata for a single sampler. Never hold samples or open descriptors."""
    def __init__(self, refresh_every=DEFAULT_REFRESH):
        if not math.isfinite(refresh_every) or refresh_every < 0:
            raise ValueError("refresh interval must be finite and nonnegative")
        self.refresh_every = refresh_every
        self.deadline = 0
        self.context = None
        self.files = {}
        self.tables = {}
        self.pressure = None
        self.pcp = None
        self.node_groups = {}

    def begin(self, observer):
        now = time.monotonic()
        context = (observer["host_id"], observer["boot_id"])
        if now >= self.deadline or context != self.context:
            self.files.clear()
            self.tables.clear()
            self.pressure = None
            self.pcp = None
            self.node_groups.clear()
            self.deadline = now + self.refresh_every
            self.context = context


class Round:
    """Ephemeral bindings. No source descriptions or sample values survive this round."""
    def __init__(self, options, stack, plan=None):
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.options = options
        self.stack = stack
        self.observer = observer_identity(options.host_id)
        self.plan = plan if plan is not None else ReadPlan()
        self.plan.begin(self.observer)
        self.request = set(options.ids)
        self.entries = {}
        self.aliases = {}
        self.issues = {}
        self.bindings = {}
        self.cache = {}

    def enabled(self, reader):
        return not self.options.sources or reader in self.options.sources

    def wants(self, *prefixes):
        return not self.request or any(k.startswith(prefixes) for k in self.request - self.aliases.keys())

    def once(self, address, fetch):
        # Cache successes and failures. Fields from one file or batch share a timestamp.
        if address not in self.cache:
            try:
                self.cache[address] = (fetch(), stamp())
            except (OSError, ValueError) as exc:
                self.cache[address] = (exc, stamp())
        value, when = self.cache[address]
        if isinstance(value, Exception):
            raise value.with_traceback(None)
        return value, when

    def bind(self, scope, factory, *args):
        try:
            return factory(*args, self.stack)
        except (OSError, ValueError) as exc:
            self.issues[scope] = str(exc)
            return None

    def alias(self, alias, key):
        if alias == key:
            return
        if alias in self.entries or self.aliases.setdefault(alias, key) != key:
            raise ValueError(f"ambiguous parameter alias: {alias}")

    def add(self, key, src, scope, fetch, aliases=()):
        if key in self.entries or key in self.aliases:
            raise ValueError(f"duplicate parameter: {key}")
        self.entries[key] = (src, scope, fetch)
        for name in aliases:
            self.alias(name, key)

    def scalar(self, key, src, instance, read, directories=(), aliases=()):
        def fetch():
            try:
                targets.ensure_live(directories)
                value, when = read()
                targets.ensure_live(directories)
                return [(instance, value, when, None)]
            except (OSError, ValueError) as exc:
                message = str(exc)
                return [(instance, None, stamp(), message if message.strip() else type(exc).__name__)]
        self.add(key, src, instance["scope"], fetch, aliases)

    def selection(self):
        keys = {self.aliases.get(k, k) for k in self.request} if self.request else set(self.entries)
        return sorted(keys)

    def describe(self):
        keys = set(self.selection())
        params = {key: {"source": src, "scope": scope}
                  for key, (src, scope, _) in self.entries.items() if key in keys}
        return {"parameters": params, "aliases": {a: k for a, k in self.aliases.items() if k in keys},
                "missing": sorted(keys - params.keys()), "issues": self.issues}

    def sampling_selection(self, selected) -> model.Selection:
        opts = self.options
        names = sorted(self.request)
        selectors = {"cgroup": str(opts.cgroup) if opts.cgroup is not None else None,
                     "device": opts.device, "data_path": str(opts.data_path),
                     "interface": opts.interface, "tid": opts.tid, "labels": dict(opts.labels),
                     "node_collectors": list(opts.node_collectors)}
        return model.Selection(mode="explicit" if names else "dynamic", requested_ids=names,
                               resolved_ids={k: self.aliases.get(k, k) for k in names},
                               sources=sorted(set(opts.sources)), selectors=selectors,
                               discovered_ids=[k for k in selected if k in self.entries])

    def bind_requests(self, prefix, instance):
        for key in self.request:
            if key.startswith(prefix):
                self.bindings[key] = instance

    def missing(self, key):
        # Bind only within the provider that actually attempted this request.
        target = self.bindings.get(key)
        scope = target["scope"] if target else self.missing_scope(key)
        item = model.Skipped(parameter_id=key, scope=scope, reason="not discovered on selected target")
        if target:
            item["instance_id"] = target["instance_id"]
        return item

    def collect(self) -> model.Context:
        rows, skipped = [], []
        selected = self.selection()
        for key in selected:
            if key not in self.entries:
                skipped.append(self.missing(key))
                continue
            src, scope, fetch = self.entries[key]
            samples = fetch()
            if not samples:
                skipped.append(model.Skipped(parameter_id=key, scope=scope, reason="no matching instance"))
            for instance, value, when, error in samples:
                rows.append(model.observation(self.observer, key, instance, src, when, value, error))
        return model.context(self.observer, rows, skipped, self.issues,
                             selection=self.sampling_selection(selected), started_at=self.started_at,
                             finished_at=datetime.now(timezone.utc).isoformat())

    def missing_scope(self, key):
        for prefix, scope in (("linux.cgroup.", "cgroup"), ("linux.block.", "block_device"),
                              ("linux.ethtool.", "net_device"), ("linux.netdev.", "net_device"),
                              ("linux.process.", "thread"), ("linux.net.", "network_namespace"),
                              ("linux.", "system"), ("os.node.", "node"), ("node_", "node"),
                              ("pcp.", "pcp"), ("os.", "pcp")):
            if key.startswith(prefix):
                return scope
        return "unknown"


def execute(options, *, describe=False, plan=None):
    from .providers import linux, external
    with ExitStack() as stack:
        current = Round(options, stack, plan)
        try:
            linux.discover(current)
            external.discover(current, describe=describe)
            return current.describe() if describe else current.collect()
        finally:
            # Per-round readers close over their round. Release them and any batch data now.
            current.entries.clear()
            current.cache.clear()
