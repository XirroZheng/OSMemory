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
        self.frozen = {}
        self.cgroup_scan = None
        self.files = {}
        self.tables = {}
        self.pressure = None
        self.pcp = None
        self.node_groups = {}

    def begin(self, observer, discovery):
        now = time.monotonic()
        context = (observer["host_id"], observer["boot_id"])
        if context != self.context:
            self.frozen.clear()
            self.cgroup_scan = None
        if context != self.context or (discovery == "periodic" and now >= self.deadline):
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
        self.sources = options.read_sources
        self.target_selectors = {}
        self.target_issues = {}
        self.stack = stack
        self.observer = observer_identity(options.host_id)
        self.plan = plan if plan is not None else ReadPlan()
        self.plan.begin(self.observer, options.discovery)
        self.explicit = set(options.ids)
        self.request = self.explicit.copy()
        # An empty string selects all names. An empty tuple selects none.
        prefixes = tuple(options.include_prefixes) or (() if options.ids else ("",))
        self.excluded = tuple(options.exclude_prefixes)
        prefixes = tuple(p for p in prefixes if not p.startswith(self.excluded))
        self.prefixes = prefixes
        if options.discovery == "once":
            self.prefixes = tuple(p for p in prefixes if p not in self.plan.frozen)
            for prefix in prefixes:
                self.request.update(self.plan.frozen.get(prefix, ()))
        self.entries = {}
        self.aliases = {}
        self.issues = {}
        self.bindings = {}
        self.cache = {}

    def enabled(self, reader):
        if self.options.discovery == "off" and reader in ("pcp", "node"):
            return False
        return not self.sources or reader in self.sources

    def matches(self, key):
        """Prefix filters apply to provider IDs, never to transport aliases."""
        return key.startswith(self.prefixes) and not key.startswith(self.excluded)

    def accepts(self, key, aliases=()):
        if key.startswith(self.excluded):
            return False
        return key.startswith(self.prefixes) or key in self.request or not self.explicit.isdisjoint(aliases)

    def scans(self, prefix, *, skip=()):
        return (not prefix.startswith(self.excluded)
                and any((p.startswith(prefix) or prefix.startswith(p)) and not p.startswith(skip)
                        for p in self.prefixes))

    def wants(self, prefix, *aliases):
        return (self.scans(prefix) or any(k.startswith(prefix) for k in self.request)
                or any(k.startswith(aliases) for k in self.explicit - self.aliases.keys()))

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
        if alias == key or (alias in self.request and alias not in self.explicit):
            return
        if alias in self.entries or self.aliases.setdefault(alias, key) != key:
            raise ValueError(f"ambiguous parameter alias: {alias}")

    def add(self, key, src, scope, fetch, aliases=(), *, instance_id=None):
        if not self.accepts(key, aliases):
            return
        # Scalars may have a distinct source per instance. A batch reader
        # supplies all its own instances and must own the key exclusively.
        existing_scope, readers = self.entries.setdefault(key, (scope, {}))
        if (key in self.aliases or existing_scope != scope or instance_id in readers
                or None in readers or (instance_id is None and readers)):
            raise ValueError(f"duplicate parameter: {key}")
        readers[instance_id] = (src, fetch)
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
        self.add(key, src, instance["scope"], fetch, aliases, instance_id=instance["instance_id"])

    def selection(self):
        return sorted(self.entries.keys() | {self.aliases.get(k, k) for k in self.request})

    def describe(self):
        keys = set(self.selection())
        params = {}
        for key, (scope, readers) in self.entries.items():
            sources = [src for src, _ in readers.values()]
            params[key] = {"source": sources[0], "scope": scope}
            if len(sources) > 1:
                params[key]["sources"] = sources
        return {"parameters": params, "aliases": {a: k for a, k in self.aliases.items() if k in keys},
                "missing": sorted(keys - params.keys()), "issues": self.target_issues | self.issues}

    def sampling_selection(self, selected) -> model.Selection:
        opts = self.options
        names = set(self.request)
        if names or opts.include_prefixes:
            # Expand scheduled prefixes to the actual request set for this tick.
            names.update(k for k in selected if self.matches(k))
        selectors = {"cgroup": None, **self.target_selectors,
                     "device": opts.device, "data_path": str(opts.data_path),
                     "interface": opts.interface, "tid": opts.tid, "labels": dict(opts.labels),
                     "node_collectors": list(opts.node_collectors),
                     "discovery": opts.discovery, "include_prefixes": list(opts.include_prefixes),
                     "exclude_prefixes": list(opts.exclude_prefixes)}
        return model.Selection(mode="explicit" if names else "dynamic", requested_ids=sorted(names),
                               resolved_ids={k: self.aliases.get(k, k) for k in names},
                               sources=sorted(set(self.sources)), selectors=selectors,
                               discovered_ids=[k for k in selected if k in self.entries])

    def bind_key(self, key, instance):
        # A skipped key can identify a target only when that target is unique.
        if self.bindings.setdefault(key, instance) != instance:
            self.bindings[key] = None

    def bind_requests(self, prefix, instance):
        for key in self.request:
            if key.startswith(prefix):
                self.bind_key(key, instance)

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
            scope, readers = self.entries[key]
            before = len(rows)
            for src, fetch in readers.values():
                for instance, value, when, error in fetch():
                    rows.append(model.observation(self.observer, key, instance, src, when, value, error))
            if len(rows) == before:
                skipped.append(model.Skipped(parameter_id=key, scope=scope, reason="no matching instance"))
        return model.context(self.observer, rows, skipped, self.target_issues | self.issues,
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
            linux.discover(current, describe=describe)
            external.discover(current, describe=describe)
            if describe:
                return current.describe()
            context = current.collect()
            if options.discovery == "once" and not current.issues:
                # Freeze names independently so a slow group never leaks into a fast tick.
                # The next round still binds targets and reads live values and labels.
                for prefix in current.prefixes:
                    current.plan.frozen[prefix] = tuple(k for k in current.entries if k.startswith(prefix))
            return context
        finally:
            # Per-round readers close over their round. Release them and any batch data now.
            current.entries.clear()
            current.cache.clear()
