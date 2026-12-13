"""Batch optional library sources without storing a local registry."""
import hashlib
import json
from pathlib import Path

import model
from . import local
from .aliases import SCALAR_PAIRS

# Process-specific providers require an explicit request, as in the original reader.
EXPLICIT = {"proc", "hotproc", "acct", "pmda", "event"}
NETWORK = set("network netclass netdev ethtool netstat arp conntrack ipvs lnstat qdisc sockstat softnet "
              "tcpstat udp_queues xfrm bonding infiniband network_route".split())


def identity(reader, domain, labels, netns=None):
    stable = dict(labels)
    if reader == "pcp" and "name" in stable:
        stable.pop("instance", None)
    locator = {"domain": domain, "labels": labels}
    if netns is not None:
        locator["netns_inode"] = netns
    data = json.dumps([reader, domain, stable, netns], sort_keys=True, ensure_ascii=True)
    return model.instance(reader, hashlib.sha256(data.encode()).hexdigest(), locator)


def register(r, key, alias, reader, name, group, domain, item, when, unit=None):
    if key in r.aliases or alias in r.aliases:
        return
    netns = Path("/proc/self/ns/net").stat().st_ino if group in NETWORK else None

    def fetch():
        result = []
        for sample in item.get("samples", []):
            labels = sample["labels"]
            if not r.options.labels.items() <= labels.items():
                continue
            instance = identity(reader, domain, labels, netns)
            value = sample["value"]
            error = None if value is not None else "no value from provider"
            result.append((instance, value, when, error))
        return result

    r.add(key, model.source(reader, name, unit=unit), reader, fetch, [alias])


def pcp(r, describe):
    if r.plan.pcp is None:
        descriptors = local.pcp(["--describe"])
        r.plan.pcp = {name: {k: spec[k] for k in ("indom", "unit") if k in spec}
                      for name, spec in descriptors.items()}
    wanted = {}
    for name, spec in r.plan.pcp.items():
        alias, key = "pcp." + name, "os." + name
        if alias in r.aliases or key in r.aliases:
            continue
        candidates = {key, alias}
        if name in SCALAR_PAIRS:
            unit, family = SCALAR_PAIRS[name]
            if spec["indom"] == "PM_INDOM_NULL" and spec.get("unit", "") == unit:
                candidates.update((family, "os.node." + family[5:]))
        if r.request and not (candidates & r.request):
            continue
        if name.partition(".")[0] in EXPLICIT and not (r.request or describe):
            continue
        wanted[name] = spec
    if not wanted:
        return
    if describe:
        result, when = {}, {}
    else:
        result, when = r.once("pcp batch", lambda: local.pcp(list(wanted)))
    for name, spec in wanted.items():
        key = "os." + name
        item = result.get(name, {})
        if not (describe or r.request) and not item.get("samples"):
            continue
        register(r, key, "pcp." + name, "pcp", name, name.partition(".")[0],
                 spec["indom"], item, when, spec.get("unit"))
        if name in SCALAR_PAIRS and spec["indom"] == "PM_INDOM_NULL":
            unit, family = SCALAR_PAIRS[name]
            if spec.get("unit", "") == unit:
                r.alias(family, key)
                r.alias("os.node." + family[5:], key)


def node(r):
    routes = r.plan.node_groups
    pending = {k for k in r.request - r.entries.keys() - r.aliases.keys()
               if k.startswith(("node_", "os.node."))}
    if pending and pending <= routes.keys():
        groups = {routes[k] for k in pending}
    else:
        groups = set(local.NODE_GROUPS)
    groups.update(r.options.node_collectors)
    (families, errors), when = r.once("node batch", lambda: local.node(groups))
    # Drop stale routes for refreshed groups. Never cache instance labels or values.
    for key in list(routes):
        if routes[key] in groups:
            del routes[key]
    for name, item in families.items():
        group = item["group"]
        key = "os.node." + name.removeprefix("node_")
        routes[name] = routes[key] = group
        if name in r.aliases or key in r.aliases:
            continue
        if r.request and not ({key, name} & r.request):
            continue
        if group in errors:
            r.issues["node." + group] = errors[group]
        register(r, key, name, "node", name, group, group, item, when)
    for group in r.options.node_collectors:
        if group in errors:
            r.issues["node." + group] = errors[group]


def discover(r, *, describe):
    for reader, binary, run in (("pcp", "pcp-reader", lambda: pcp(r, describe)), ("node", "node", lambda: node(r))):
        if not r.enabled(reader):
            continue
        remaining = r.request - r.entries.keys() - r.aliases.keys()
        if r.request:
            if reader == "node" and not any(k.startswith(("os.node.", "node_")) for k in remaining):
                continue
            if reader == "pcp":
                pairs = {alias for _, family in SCALAR_PAIRS.values() for alias in (family, "os.node." + family[5:])}
                if not (pairs & remaining or any(k.startswith(("os.", "pcp.")) and
                                                 not k.startswith("os.node.") for k in remaining)):
                    continue
        if not (local.RUNTIME / binary).exists():
            if reader in r.options.sources:
                r.issues[reader] = "local reader is not installed"
            continue
        try:
            run()
        except (OSError, ValueError) as exc:
            if reader == "pcp":
                r.plan.pcp = None
            else:
                r.plan.node_groups.clear()
            r.issues[reader] = str(exc)
