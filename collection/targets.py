"""Bind and verify Linux target instances during one collection round."""
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import re
import socket
import threading
from uuid import uuid4


@dataclass
class Directory:
    path: Path
    pinned: Path
    locator: dict
    identity: str


def pin(path, stack):
    fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    stack.callback(os.close, fd)
    return fd, Path(f"/proc/self/fd/{fd}")


def mount_path(text):
    return Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), text))


def fd_mount_id(fd):
    info = Path(f"/proc/self/fdinfo/{fd}").read_text()
    match = re.search(r"^mnt_id:\s*(\d+)$", info, re.M)
    if not match:
        raise OSError("mount identity missing in fdinfo")
    return int(match[1])


def cgroup_mounts():
    mounts = {}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        before, after = line.split(" - ", 1)
        if after.split()[0] == "cgroup2":
            mount_id, _, _, root, point, *_ = before.split()
            mounts[int(mount_id)] = (mount_path(root), mount_path(point))
    return mounts


def find_cgroup(explicit, stack, mounts=None):
    if mounts is None:
        mounts = cgroup_mounts()
    if explicit is None:
        membership = Path("/proc/self/cgroup").read_text().splitlines()
        own = next((Path(s[3:]) for s in membership if s.startswith("0::")), None)
        if own is None or not own.is_absolute() or ".." in own.parts:
            raise ValueError("current unified cgroup is outside the visible hierarchy")
        candidates = [point / own.relative_to(root) for root, point in mounts.values()
                      if own.is_relative_to(root)]
    else:
        candidates = [explicit.resolve(strict=True)]
    last_error = "no accessible matching cgroup v2 mount"
    for path in candidates:
        try:
            fd, pinned = pin(path, stack)
            mount_id = fd_mount_id(fd)
            if mount_id not in mounts:
                continue
            root, point = mounts[mount_id]
            logical = root / path.relative_to(point)
            stat = os.fstat(fd)
            locator = {"mount_id": mount_id, "inode": stat.st_ino, "path": str(logical)}
            return Directory(path, pinned, locator, f"cg:{stat.st_dev}:{stat.st_ino}")
        except OSError as exc:
            last_error = str(exc)
    raise ValueError(last_error)


def find_disk(device, data_path, stack):
    if device is None:
        dev = data_path.stat().st_dev
        path = Path(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}").resolve(strict=True)
        if (path / "partition").is_file():
            path = path.parent
    else:
        if device in (".", "..") or not device or "/" in device:
            raise ValueError("--device expects a kernel whole-disk name such as sdd")
        path = (Path("/sys/block") / device).resolve(strict=True)
    _, pinned = pin(path, stack)
    number = (pinned / "dev").read_text().strip()
    locator = {"major_minor": number, "sysfs_path": str(path)}
    try:
        seq = int((pinned / "diskseq").read_text().strip())
    except FileNotFoundError:
        seq = 0
    if seq:
        locator["diskseq"] = seq
    # When the kernel supplies no generation, avoid joining across hotplug.
    identity = f"disk:{number}:{seq or uuid4()}"
    return Directory(path, pinned, locator, identity)


def ensure_live(directories):
    for directory in directories:
        if not directory.pinned.stat().st_nlink:
            raise FileNotFoundError(errno.ENOENT, "target was removed", str(directory.path))
        if "major_minor" in directory.locator:
            number = (directory.pinned / "dev").read_text().strip()
            if number != directory.locator["major_minor"]:
                raise FileNotFoundError(errno.ENOENT, "device identity changed", str(directory.path))
        if "ifindex" in directory.locator:
            if socket.if_nametoindex(directory.locator["ifname"]) != directory.locator["ifindex"]:
                raise FileNotFoundError(errno.ENODEV, "network interface changed", str(directory.path))
        if "tid" in directory.locator:
            if task_start(directory.path) != directory.locator["start_time_ticks"]:
                raise FileNotFoundError(errno.ENOENT, "thread identity changed", str(directory.path))


def task_start(path):
    # After the closing parenthesis of comm, field 3 is the first token.
    fields = (path / "stat").read_text().rsplit(")", 1)[-1].split()
    if len(fields) < 20:
        raise ValueError("malformed thread stat")
    return int(fields[19])


def find_thread(tid, stack):
    tid = threading.get_native_id() if tid is None else tid
    if int(Path("/proc/thread-self").resolve().name) != threading.get_native_id():
        raise ValueError("procfs and calling PID namespaces use different thread IDs")
    path = Path("/proc") / str(tid)
    _, pinned = pin(path, stack)
    start = task_start(pinned)
    ns = Path("/proc/self/ns/pid").stat().st_ino
    return Directory(path, pinned, {"pidns_inode": ns, "tid": tid, "start_time_ticks": start},
                     f"thread:{ns}:{tid}:{start}")


def find_interface(name, stack):
    if name is None:
        links = sorted(socket.if_nameindex(), key=lambda item: (item[1] == "lo", item[0]))
        if not links:
            raise ValueError("no visible network interface")
        _, name = links[0]
    index = socket.if_nametoindex(name)
    ns = Path("/proc/self/ns/net").stat().st_ino
    path = Path("/sys/class/net") / name
    fd, pinned = pin(path, stack)
    if int((pinned / "ifindex").read_text().strip()) != index:
        raise ValueError("network namespace disagrees with sysfs for this interface")
    stat = os.fstat(fd)
    locator = {"ifindex": index, "ifname": name, "netns_inode": ns}
    return Directory(path, pinned, locator, f"link:{ns}:{index}:{stat.st_dev}:{stat.st_ino}")
