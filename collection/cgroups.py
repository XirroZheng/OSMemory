"""Select cgroup v2 targets independently of parameter name discovery."""
from collections import deque
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import partial
import os
from pathlib import Path
import time

from . import targets

# A limit on matches alone does not bound work on a large idle or filtered tree.
MAX_DIRECTORIES = 1024


@dataclass
class Scan:
    root: tuple
    deadline: float
    paths: tuple
    issues: dict


def has_tasks(path):
    # cgroup.events/populated includes descendants. Threads belong to the group
    # itself, even in threaded subtrees. Only test for a byte, never retain IDs.
    with (path / "cgroup.threads").open("rb", buffering=0) as stream:
        return bool(stream.read(1))


def scan(root, opts, fixed, now):
    """Breadth first, with stable order within each directory and no symlink walks."""
    paths, issues = [], {}
    pending = deque([(root.path, 0)])
    remaining = MAX_DIRECTORIES - 1
    device = root.pinned.stat().st_dev
    while pending:
        path, depth = pending.popleft()
        matches = not opts.cgroup_match or any(fnmatchcase(path.name, p) for p in opts.cgroup_match)
        try:
            if path not in fixed and matches and has_tasks(path):
                if len(paths) >= opts.cgroup_limit:
                    issues["cgroup.limit"] = f"more than {opts.cgroup_limit} active matches; narrow the scan"
                    break
                paths.append(path)
        except OSError as exc:
            # A parent's task file and its child directories have independent permissions.
            issues[f"cgroup.tasks:{path}"] = str(exc)
        if depth >= opts.cgroup_depth:
            continue
        children = []
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        if remaining == 0:
                            issues["cgroup.scan"] = f"scan clipped at {MAX_DIRECTORIES} directories"
                            break
                        if entry.stat(follow_symlinks=False).st_dev == device:
                            children.append(Path(entry.path))
                            remaining -= 1
                    except OSError as exc:
                        issues[f"cgroup.scan:{entry.path}"] = str(exc)
        except OSError as exc:
            issues[f"cgroup.scan:{path}"] = str(exc)
        pending.extend((child, depth + 1) for child in sorted(children))
    return Scan((root.path, root.identity), now + opts.cgroup_refresh_every, tuple(paths), issues)


def select(r):
    """Bind current targets each round. Cache only the bounded list of candidate paths."""
    opts = r.options
    paths = opts.cgroup_paths
    if not paths and not opts.active_cgroups:
        own = r.bind("cgroup", targets.find_cgroup, None)
        return [own] if own else []

    if len(paths) == 1:
        r.target_selectors["cgroup"] = str(paths[0])
    try:
        bind_group = partial(targets.find_cgroup, mounts=targets.cgroup_mounts())
    except (OSError, ValueError) as exc:
        r.issues["cgroup.mounts"] = str(exc)
        return []
    groups = {}
    for path in paths:
        group = r.bind(f"cgroup:{path}", bind_group, path)
        if group:
            groups.setdefault(group.identity, group)
    if opts.active_cgroups:
        r.target_selectors["active_cgroups"] = {
            "root": str(opts.active_cgroups), "match": list(opts.cgroup_match),
            "depth": opts.cgroup_depth, "limit": opts.cgroup_limit, "refresh_every": opts.cgroup_refresh_every}
        root = r.bind("cgroup.root", bind_group, Path(opts.active_cgroups))
        if root:
            now = time.monotonic()
            cached = r.plan.cgroup_scan
            if cached is None or cached.root != (root.path, root.identity) or now >= cached.deadline:
                cached = scan(root, opts, {g.path for g in groups.values()}, now)
                r.plan.cgroup_scan = cached
            # A clipped target set must not restart one-time field discovery.
            r.target_issues.update(cached.issues)
            for path in cached.paths:
                group = r.bind(f"cgroup:{path}", bind_group, path)
                if group is None or group.identity in groups:
                    continue
                if not group.path.is_relative_to(root.path) or group.locator["mount_id"] != root.locator["mount_id"]:
                    r.issues[f"cgroup:{path}"] = "target left the selected cgroup mount"
                    continue
                try:
                    if has_tasks(group.pinned):
                        groups[group.identity] = group
                except OSError as exc:
                    r.issues[f"cgroup:{path}"] = str(exc)
        if not groups and not r.issues:
            r.issues["cgroup.active"] = "no matching cgroup with direct tasks"
    if len(paths) > 1 or opts.active_cgroups:
        r.target_selectors["cgroups"] = [str(p) for p in paths]
        r.target_selectors["cgroup_targets"] = [
            {"path": str(g.path), "instance_id": g.identity} for g in groups.values()]
    return list(groups.values())
