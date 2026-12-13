"""Technical source equivalences. These rules never create parameters."""
import re

from . import local

SCALAR_PAIRS = {
    "kernel.all.boottime": ("sec", "node_boot_time_seconds"),
    "kernel.all.intr": ("count", "node_intr_total"),
    "kernel.all.sysfork": ("count", "node_forks_total"),
    "kernel.all.running": ("", "node_procs_running"),
    "kernel.all.blocked": ("", "node_procs_blocked"),
    "kernel.all.entropy.avail": ("", "node_entropy_available_bits"),
    "kernel.all.entropy.poolsize": ("", "node_entropy_pool_size_bits"),
    "kernel.all.pressure.io.full.total": ("microsec", "node_pressure_io_stalled_seconds_total"),
    "kernel.all.pressure.memory.full.total": ("microsec", "node_pressure_memory_stalled_seconds_total"),
}

MEMINFO = {"MemFree": "free", "Buffers": "bufmem", "Cached": "cached", "SwapCached": "swapCached",
           "Active": "active", "Inactive": "inactive", "SwapFree": "swapFree", "SwapTotal": "swapTotal",
           "Dirty": "dirty", "Writeback": "writeback", "Mapped": "mapped", "Slab": "slab",
           "PageTables": "pageTables", "AnonPages": "anonpages", "Committed_AS": "committed_AS",
           "CommitLimit": "commitLimit", "Mlocked": "mlocked", "Shmem": "shmem",
           "MemAvailable": "available", "Active(anon)": "active_anon", "Active(file)": "active_file",
           "Inactive(anon)": "inactive_anon", "Inactive(file)": "inactive_file",
           "AnonHugePages": "anonhugepages", "Bounce": "bounce", "HardwareCorrupted": "corrupthardware",
           "FileHugePages": "filehugepages", "FilePmdMapped": "filepmdmapped", "Hugetlb": "hugetlb",
           "KernelStack": "kernelStack", "KReclaimable": "kreclaimable", "NFS_Unstable": "NFS_Unstable",
           "Percpu": "percpu", "ShmemHugePages": "shmemhugepages", "ShmemPmdMapped": "shmempmdmapped",
           "SReclaimable": "slabReclaimable", "SUnreclaim": "slabUnreclaimable", "Unevictable": "unevictable",
           "VmallocChunk": "vmallocChunk", "VmallocTotal": "vmallocTotal", "VmallocUsed": "vmallocUsed",
           "DirectMap1G": "directMap1G", "DirectMap2M": "directMap2M", "DirectMap4k": "directMap4k",
           "HugePages_Free": "hugepagesFree", "HugePages_Rsvd": "hugepagesRsvd",
           "HugePages_Surp": "hugepagesSurp", "HugePages_Total": "hugepagesTotal",
           "CmaFree": "cmafree", "CmaTotal": "cmatotal", "Zswap": "zswap", "Zswapped": "zswapped"}
CAPACITY_FIELDS = {
    "MemTotal": {"mem.physmem": "Kbyte", "hinv.physmem": "Mbyte"},
    "Hugepagesize": {"hinv.hugepagesize": "byte"},
}


def linux_names(group, field, unit):
    """Only alias fields from the same Linux source with a known conversion."""
    if group == "vmstat":
        return "mem.vmstat." + field, "node_vmstat_" + field
    if group == "meminfo":
        key = "mem.util." + MEMINFO[field] if field in MEMINFO else None
        label = field.replace("(", "_").replace(")", "")
        return key, "node_memory_" + label + ("_bytes" if unit == "kB" else "")
    if group == "snmp6":
        match = re.fullmatch(r"(Ip6|Icmp6|Udp6|UdpLite6)(.+)", field)
        if not match:
            return None, None
        protocol, key = match.groups()
    else:
        protocol, key = field.split(".", 1)
    # TCP and TCP extensions share the TCP branch. Other protocols are
    # kept distinct unless their PMNS mapping has been checked.
    branch = {"Tcp": "tcp", "TcpExt": "tcp", "Udp": "udp", "Icmp": "icmp", "Ip": "ip",
              "Udp6": "udp6", "Icmp6": "icmp6", "Ip6": "ip6"}.get(protocol)
    return (f"network.{branch}.{key.lower()}" if branch else None), f"node_netstat_{protocol}_{key}"


def provider_names(pcp=None, node=None):
    if pcp:
        yield "pcp." + pcp
        yield "os." + pcp
    if node:
        yield node
        yield "os.node." + node.removeprefix("node_")


FILE_PAIRS = {
    "linux.kernel.pid_max": ("kernel.all.pid_max", "node_processes_max_processes"),
    "linux.kernel.threads-max": (None, "node_processes_max_threads"),
    "linux.fs.aio-max-nr": ("vfs.aio.max", None),
    "linux.fs.file-max": ("vfs.files.max", "node_filefd_maximum"),
    "linux.net.netfilter.nf_conntrack_max": (None, "node_nf_conntrack_entries_limit"),
    "linux.kernel.msgmnb": ("ipc.msg.max_defmsgq", None),
    "linux.kernel.msgmax": ("ipc.msg.max_msgsz", None),
    "linux.kernel.msgmni": ("ipc.msg.max_msgqid", None),
    "linux.kernel.shmmni": ("ipc.shm.max_seg", None),
    "linux.kernel.shmmax": ("ipc.shm.max_segsz", None),
    "linux.kernel.shmall": ("ipc.shm.max_shmsys", None),
    "linux.ksm.run": ("mem.ksm.run_state", "node_ksmd_run"),
    "linux.ksm.sleep_millisecs": ("mem.ksm.sleep_time", "node_ksmd_sleep_seconds"),
    "linux.zswap.enabled": ("sysfs.module.zswap.enabled", None),
    "linux.zswap.max_pool_percent": ("sysfs.module.zswap.max_pool_percent", None),
}
FILE_IDS = {name: key for key, pair in FILE_PAIRS.items() for name in provider_names(*pair)}


def file_id(name):
    """Route an alias to a candidate only. The file must be present to claim it."""
    if name.startswith("linux."):
        return name
    if name in FILE_IDS:
        return FILE_IDS[name]
    for prefix in ("pcp.mem.ksm.", "os.mem.ksm.", "node_ksmd_", "os.node.ksmd_"):
        if name.startswith(prefix):
            field = name[len(prefix):]
            if field == "full_scans_total":
                field = "full_scans"
            return "linux.ksm." + field
    return None


def file_aliases(key):
    pair = FILE_PAIRS.get(key)
    if pair:
        yield from provider_names(*pair)
    elif key.startswith("linux.ksm."):
        field = key.split(".")[-1]
        yield from provider_names("mem.ksm." + field, "node_ksmd_" + field + ("_total" if field == "full_scans" else ""))


STAT_NAMES = {"ctxt": "pswitch", "btime": "boottime", "processes": "sysfork",
              "procs_running": "running", "procs_blocked": "blocked"}


def table_aliases(group, field, unit):
    if group in local.TABLES:
        yield from provider_names(*linux_names(group, field, unit))
        if group == "meminfo":
            for pcp in CAPACITY_FIELDS.get(field, {}):
                yield from provider_names(pcp)
    elif group == "stat":
        name = STAT_NAMES.get(field)
        if name:
            pcp = "kernel.all." + name
            node = "node_context_switches_total" if field == "ctxt" else SCALAR_PAIRS[pcp][1]
            yield from provider_names(pcp, node)
    elif group.startswith("pressure.") and field.endswith(".total"):
        resource = group.split(".")[1]
        state = "waiting" if field == "some.total" else "stalled"
        yield from provider_names("kernel.all." + group + "." + field,
                                  f"node_pressure_{resource}_{state}_seconds_total")


# Filter by transport before reading a table. Only its live columns can claim an alias.
TABLE_PREFIXES = {
    "meminfo": (*provider_names("mem.util.", "node_memory_"),
                *(name for field in CAPACITY_FIELDS for name in table_aliases("meminfo", field, "kB"))),
    "vmstat": tuple(provider_names("mem.vmstat.", "node_vmstat_")),
    "stat": tuple(name for field in STAT_NAMES for name in table_aliases("stat", field, "")),
    "pressure": tuple(provider_names("kernel.all.pressure.", "node_pressure_")),
}
for group in ("snmp", "netstat", "snmp6"):
    TABLE_PREFIXES[group] = tuple(provider_names("network.", "node_netstat_"))
