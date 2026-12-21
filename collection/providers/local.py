"""Read Linux tables once per round, or request a batch from a local library."""
import json
import os
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from ..targets import fd_mount_id, mount_path

RUNTIME = Path(__file__).resolve().parent / "_runtime"
TABLES = {"meminfo": "/proc/meminfo", "vmstat": "/proc/vmstat",
          "snmp": "/proc/net/snmp", "netstat": "/proc/net/netstat", "snmp6": "/proc/net/snmp6"}
NODE_GROUPS = """
arp bcache bonding btrfs conntrack cpu cpufreq diskstats dmi dmmultipath edac entropy
fibrechannel filefd filesystem hwmon infiniband ipvs kernel_hung loadavg mdadm meminfo
netclass netdev netstat nfs nfsd nvme os powersupplyclass pressure rapl schedstat selinux
sockstat softnet stat tapestats thermal_zone time timex udp_queues uname vmstat watchdog xfs zfs
buddyinfo cgroups cpu_vulnerabilities drm drbd ethtool interrupts ksmd lnstat meminfo_numa
mountstats network_route nvmesubsystem pcidevice processes qdisc slabinfo softirqs swap
tainted tcpstat xfrm zoneinfo
""".split()


def parse_table(group, raw):
    """Yield (kernel field, value, unit). Leave unknown kernel units unspecified."""
    lines = [line.split() for line in raw.splitlines() if line.strip()]
    if group in ("snmp", "netstat"):
        if len(lines) % 2:
            raise ValueError("unpaired protocol counters")
        for header, values in zip(lines[::2], lines[1::2]):
            if header[0] != values[0] or len(set(header)) != len(header):
                raise ValueError("invalid protocol counter header")
            for field, text in zip(header[1:], values[1:], strict=True):
                yield header[0].rstrip(":") + "." + field, int(text), ""
    else:
        for key, value, *units in lines:
            if units and units != ["kB"]:
                raise ValueError("unexpected kernel unit")
            yield key.rstrip(":"), int(value), "kB" if units else ""


def run(binary, args):
    env = dict(os.environ)
    if binary == "pcp-reader":
        env.update(LD_LIBRARY_PATH=".", PCP_CONF="./pcp.conf", PCP_BINADM_DIR=".",
                   PCP_PMDAS_DIR=".", PCP_VAR_DIR=".", PCP_SYSCONF_DIR=".", PCP_TMP_DIR=".")
    try:
        process = subprocess.run([f"./{binary}", *args], cwd=RUNTIME, env=env,
                                 check=False, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"{binary} timed out") from exc
    if process.returncode:
        detail = process.stderr.decode(errors="replace")[:300]
        raise OSError(f"{binary} exited {process.returncode}: {detail}")
    return process.stdout.decode("utf-8", errors="replace")


def pcp(names):
    if not names:
        return {}
    return {row["name"]: row for row in map(json.loads, run("pcp-reader", names).splitlines())}


def visible_mounts(lines):
    """statfs(path) only sees the top of a mount stack. Do not guess from line order."""
    points = defaultdict(dict)
    for line in lines:
        fields = line.split()
        points[fields[4]][int(fields[0])] = line
    hidden = set()
    for point, mounts in points.items():
        if len(mounts) < 2:
            continue
        try:
            fd = os.open(mount_path(point), os.O_PATH | os.O_CLOEXEC)
            try:
                visible = fd_mount_id(fd)
            finally:
                os.close(fd)
        except OSError:
            continue
        if visible in mounts:
            hidden.update(line for mid, line in mounts.items() if mid != visible)
    return "".join(line for line in lines if line not in hidden) if hidden else None


def node(groups):
    groups = set(groups)
    if "filesystem" not in groups:
        return _node(groups)
    try:
        rows = Path("/proc/1/mountinfo").read_text(errors="surrogateescape").splitlines(keepends=True)
        view = visible_mounts(rows)
    except OSError:
        view = None
    if view is None:
        return _node(groups)

    # Only the filesystem collector gets this view. Other collectors need real procfs.
    metrics, errors = _node(groups - {"filesystem"})
    try:
        with TemporaryDirectory(prefix="osmemory-mounts-") as directory:
            for pid in ("1", "self"):
                path = Path(directory) / pid
                path.mkdir()
                (path / "mountinfo").write_text(view, errors="surrogateescape")
            files, issues = _node({"filesystem"}, procfs=directory)
        metrics.update(files)
        errors.update(issues)
    except (OSError, ValueError) as exc:
        errors["filesystem"] = str(exc)
    return metrics, errors


def _node(groups, *, procfs=None):
    if not groups:
        return {}, {}
    if not all(re.fullmatch(r"[a-z0-9_]+", group) for group in groups):
        raise ValueError("invalid collector group name")
    args = ["--collector." + group for group in sorted(groups)]
    if procfs:
        args.append("--path.procfs=" + procfs)
    args.extend(("--collector.vmstat.fields=.*", "--collector.netstat.fields=.*",
                 "--collector.netdev.enable-detailed-metrics"))
    result = json.loads(run("node", args))
    return result["metrics"], result["errors"]
