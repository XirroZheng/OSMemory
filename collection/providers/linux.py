"""Bind Linux interfaces from directory entries, table headers and kernel queries."""
import dataclasses
import errno
import json
import os
import stat
import subprocess
from pathlib import Path

import model

from .. import cgroups, targets
from . import aliases, local

SYSCTL = Path("/proc/sys")
KSM = Path("/sys/kernel/mm/ksm")
ZSWAP = Path("/sys/module/zswap/parameters")
MAX_BYTES = 1 << 20


def text(path):
    # Small sysctl files should not require a 1 MiB allocation per open.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(4096)
        if len(raw) == 4096:
            raw += stream.read(MAX_BYTES + 1 - len(raw))
    if len(raw) > MAX_BYTES:
        raise ValueError("parameter exceeds one MiB")
    return raw.decode("utf-8").removesuffix("\n")


def signature(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_mtime_ns


def readable(info):
    return stat.S_ISREG(info.st_mode) and bool(info.st_mode & 0o444)


def names(path, recursive=False, directories=None, descend=None):
    if directories is not None:
        directories[path] = signature(path)
    with os.scandir(path) as entries:
        for entry in sorted(entries, key=lambda e: e.name):
            item = Path(entry.path)
            try:
                if recursive and entry.is_dir(follow_symlinks=False):
                    if descend is None or descend(item):
                        yield from names(item, True, directories, descend)
                elif readable(entry.stat(follow_symlinks=False)):
                    yield item
            except FileNotFoundError:
                continue


def suffix(rel, recursive):
    if not recursive:
        return str(rel)
    return ".".join(p.replace("%", "%25").replace(".", "%2E") for p in rel.parts)


def allowed(rel, reader):
    return reader != "sysctl" or (
        rel.as_posix() not in ("vm/stat_refresh", "kernel/random/uuid")
        and rel.name not in ("tcp_fastopen_key", "stable_secret")
    )


def direct(root, name, recursive, directories):
    """Resolve only IDs that could have been emitted by names(), without following links."""
    parts = name.split(".") if recursive else [name]
    if recursive:
        parts = [p.replace("%2E", ".").replace("%25", "%") for p in parts]
    if any(not p or p in (".", "..") or "/" in p or "\0" in p for p in parts):
        return None
    rel = Path(*parts)
    if suffix(rel, recursive) != name:
        return None
    try:
        parent = root
        for part in parts[:-1]:
            parent = parent / part
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode):
                return None
            directories[parent] = (info.st_dev, info.st_ino, info.st_mtime_ns)
        if readable((root / rel).lstat()):
            return rel
    except (FileNotFoundError, NotADirectoryError):
        pass
    return None


@dataclasses.dataclass
class FileMap:
    identity: tuple
    directories: dict = dataclasses.field(default_factory=dict)
    entries: dict = dataclasses.field(default_factory=dict)

    def current(self, identity):
        if identity != self.identity:
            return False
        try:
            return all(signature(p) == stamp for p, stamp in self.directories.items())
        except OSError:
            return False

    def add(self, key, rel, reader):
        if allowed(rel, reader):
            self.entries[key] = (rel, tuple(aliases.file_aliases(key)))


def read_file(r, path, slot):
    try:
        return r.once(path, lambda: text(path))
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENODEV, errno.ESTALE, errno.ELOOP, errno.ENOTDIR):
            r.plan.files.pop(slot, None)
        raise


def files(r, root, prefix, reader, instance, *, directory=None, display=None, keys=None, skip=()):
    if keys is None:
        keys = {k for k in r.request if k.startswith(prefix)}
    scan = r.scans(prefix, skip=skip)
    if not scan and not keys:
        return
    recursive = reader == "sysctl"
    # A restricted directory walk must never hide names from another cadence.
    slot = (prefix, r.prefixes if scan else (), directory.identity if reader == "cgroup" else None)
    try:
        net = namespace() if recursive else None
        for key in keys:
            r.bind_key(key, net if recursive and key.startswith("linux.net.") else instance)
        # Pinned directory FDs are valid for this round only. Retain relative names.
        identity = (display or root, instance["instance_id"], signature(root), net and net["instance_id"])
        mapping = r.plan.files.get(slot)
        if mapping is None or not mapping.current(identity):
            mapping = FileMap(identity)
            if scan:
                def descend(path):
                    return r.scans(prefix + suffix(path.relative_to(root), True) + ".")

                for path in names(root, recursive, mapping.directories if recursive else None, descend):
                    rel = path.relative_to(root)
                    mapping.add(prefix + suffix(rel, recursive), rel, reader)
            r.plan.files[slot] = mapping
        for key in keys - mapping.entries.keys():
            rel = direct(root, key[len(prefix):], recursive, mapping.directories)
            if rel is not None:
                mapping.add(key, rel, reader)
        selected = mapping.entries if scan else keys & mapping.entries.keys()
        for key in selected:
            rel, alternate = mapping.entries[key]
            if key not in keys and not r.matches(key):
                continue
            bound = net if recursive and rel.parts[0] == "net" else instance
            r.scalar(key, model.source(reader, (display or root) / rel), bound,
                     lambda p=root / rel: read_file(r, p, slot),
                     (directory,) if directory else (), alternate)
    except OSError as exc:
        r.plan.files.pop(slot, None)
        r.issues[str(display or root)] = str(exc)


def namespace():
    inode = Path("/proc/self/ns/net").stat().st_ino
    return model.instance("network_namespace", f"net:{inode}", {"inode": inode})


def bound(scope, directory):
    return model.instance(scope, directory.identity, directory.locator)


def ring_fields(name):
    if name.startswith("-"):
        raise ValueError("invalid interface name")
    try:
        proc = subprocess.run(["ethtool", "--json", "-g", name], check=False, capture_output=True,
                              text=True, timeout=3, env={**os.environ, "LC_ALL": "C"})
    except subprocess.TimeoutExpired as exc:
        raise OSError("ethtool query timed out") from exc
    if proc.returncode:
        raise OSError(proc.stderr.strip() or f"ethtool exited {proc.returncode}")
    result = json.loads(proc.stdout)
    if (not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict)
            or result[0].get("ifname") != name):
        raise ValueError("unexpected ethtool result")
    return {k: v for k, v in result[0].items() if k != "ifname" and v is not None}


def cgroup_files(r, describe):
    groups = cgroups.select(r)
    live = {cg.identity for cg in groups}
    for slot in list(r.plan.files):
        if slot[0] == "linux.cgroup." and slot[2] not in live:
            del r.plan.files[slot]
    keys = {k for k in r.request if k.startswith("linux.cgroup.")}
    for cg in groups:
        files(r, cg.pinned, "linux.cgroup.", "cgroup", bound("cgroup", cg),
              directory=cg, display=cg.path, keys=keys)
    if describe or len(groups) < 2:
        return
    # A frozen list of dynamically discovered names is not a uniform field request.
    if not (r.explicit or r.options.include_prefixes):
        r.target_selectors["cgroup_fields_per_target"] = True
        return
    for key, (scope, readers) in r.entries.items():
        if scope != "cgroup":
            continue
        for cg in groups:
            if cg.identity not in readers:
                source = model.source("cgroup", cg.path / key.removeprefix("linux.cgroup."))
                r.scalar(key, source, bound("cgroup", cg), unavailable, (cg,))


def unavailable():
    raise ValueError("requested cgroup file unavailable on this target")


def device_files(r, describe):
    if r.enabled("cgroup") and r.wants("linux.cgroup."):
        cgroup_files(r, describe)
    if r.enabled("sysfs") and r.wants("linux.block."):
        disk = r.bind("block_device", targets.find_disk, r.options.device, Path(r.options.data_path))
        if disk:
            instance = bound("block_device", disk)
            files(r, disk.pinned / "queue", "linux.block.", "sysfs", instance,
                  directory=disk, display=disk.path / "queue")
            path = disk.pinned / "stat"
            if r.wants("linux.block.stat") and path.is_file():
                r.scalar("linux.block.stat", model.source("sysfs", disk.path / "stat"), instance,
                         lambda: r.once(path, lambda: text(path)), (disk,))
    net = r.enabled("sysfs") and r.wants("linux.netdev.")
    rings = r.enabled("ethtool") and r.wants("linux.ethtool.")
    if net or rings:
        link = r.bind("net_device", targets.find_interface, r.options.interface)
        if link:
            instance = bound("net_device", link)
            if net:
                files(r, link.pinned, "linux.netdev.", "sysfs", instance, directory=link, display=link.path)
                files(r, link.pinned / "statistics", "linux.netdev.statistics.", "sysfs", instance,
                      directory=link, display=link.path / "statistics")
            if rings:
                r.bind_requests("linux.ethtool.", instance)
                name = link.locator["ifname"]
                try:
                    targets.ensure_live([link])
                    fields, when = r.once(("ring", name), lambda: ring_fields(name))
                    for field, value in fields.items():
                        r.scalar("linux.ethtool.rings." + field, model.source("ethtool", name, field),
                                 instance, lambda v=value: (v, when), (link,))
                except (OSError, ValueError) as exc:
                    r.issues["ethtool"] = str(exc)
    if r.enabled("syscall") and r.wants("linux.process."):
        thread = r.bind("thread", targets.find_thread, r.options.tid)
        if thread:
            instance = bound("thread", thread)
            r.bind_requests("linux.process.", instance)
            tid = thread.locator["tid"]
            r.scalar("linux.process.nice", model.source("syscall", "getpriority(PRIO_PROCESS)"),
                     instance, lambda: r.once(("nice", tid), lambda: os.getpriority(os.PRIO_PROCESS, tid)),
                     (thread,))


def proc_fields(group, raw):
    if group in local.TABLES:
        yield from local.parse_table(group, raw)
    elif group.startswith("pressure."):
        for line in raw.splitlines():
            row, *pairs = line.split()
            for pair in pairs:
                field, value = pair.split("=", 1)
                yield f"{row}.{field}", value, ""
    else:
        for line in raw.splitlines():
            name, data = line.split(None, 1)
            yield name, data, ""


def tables(r):
    paths = dict(local.TABLES, stat="/proc/stat")
    pressure = Path("/proc/pressure")
    r.bind_requests("os.pressure.", model.instance("system", "system"))
    if not r.scans("os.pressure."):
        # Exact IDs need no pressure directory walk, including provider aliases.
        for key in r.request:
            for prefix in ("os.pressure.", *aliases.TABLE_PREFIXES["pressure"]):
                if key.startswith(prefix):
                    name = key[len(prefix):].split("_" if prefix.endswith("_") else ".", 1)[0]
                    if name.isascii() and name.isalnum():
                        paths["pressure." + name] = str(pressure / name)
    elif pressure.is_dir():
        try:
            stamp = signature(pressure)
            if r.plan.pressure is None or r.plan.pressure[0] != stamp:
                r.plan.pressure = stamp, {"pressure." + p.name: str(p) for p in names(pressure)}
            paths.update(r.plan.pressure[1])
        except OSError as exc:
            r.plan.pressure = None
            r.issues[str(pressure)] = str(exc)
    for group, location in paths.items():
        prefix = "os." + group + "."
        if not r.wants(prefix, *aliases.TABLE_PREFIXES.get(group.partition(".")[0], ())):
            continue
        path = Path(location)
        instance = namespace() if location.startswith("/proc/net/") else model.instance("system", "system")
        # A missing column still belongs to the table's target scope.
        r.bind_requests(prefix, instance)
        try:
            raw, when = r.once(path, lambda p=path: text(p))
            values = list(proc_fields(group, raw))
        except (OSError, ValueError) as exc:
            if group.startswith("pressure."):
                r.plan.pressure = None
            r.issues[location] = str(exc)
            continue
        # Reuse field routes, never positions or values. Headers may change between reads.
        previous = r.plan.tables.get(group, {})
        routes = {}
        for field, value, unit in values:
            route = previous.get((field, unit))
            if route is None:
                slug = field.replace("(", "_").replace(")", "")
                route = prefix + slug, tuple(aliases.table_aliases(group, field, unit))
            routes[field, unit] = route
            key, alternate = route
            if not r.accepts(key, alternate):
                continue
            r.scalar(key, model.source("procfs", path, field, unit), instance,
                     lambda v=value, t=when: (v, t), aliases=alternate)
        r.plan.tables[group] = routes


def discover(r, *, describe=False):
    if r.options.labels:
        return
    system = model.instance("system", "system")
    candidates = {key for name in r.explicit if (key := aliases.file_id(name))}
    candidates.update(k for k in r.request if k.startswith("linux."))
    if r.enabled("sysctl"):
        other = ("linux.block.", "linux.cgroup.", "linux.process.", "linux.netdev.",
                 "linux.ethtool.", "linux.ksm.", "linux.zswap.")
        keys = {key for key in candidates if not key.startswith(other)}
        files(r, SYSCTL, "linux.", "sysctl", system, keys=keys, skip=other)
    if r.enabled("sysfs"):
        for root, prefix in ((KSM, "linux.ksm."), (ZSWAP, "linux.zswap.")):
            keys = {key for key in candidates if key.startswith(prefix)}
            if (r.scans(prefix) or keys) and root.is_dir():
                files(r, root, prefix, "sysfs", system, keys=keys)
    device_files(r, describe)
    if r.enabled("procfs"):
        tables(r)
