"""Discovery and target identity without requiring optional provider installations."""
from contextlib import ExitStack
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from . import Options, discover, prepare, read
from .engine import Round
from .providers import external, linux, local


class DiscoveryTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(linux, "SYSCTL", self.root))
        self.path = self.root / "future"
        self.path.write_text("1 2 3\n")

    def test_new_files_and_disappearance_are_live(self):
        sample = prepare(sources=["sysctl"])
        self.assertEqual([r["parameter_id"] for r in sample()["records"]], ["linux.future"])
        previous = self.root.stat().st_mtime_ns
        (self.root / "another").write_text("0\n")
        self.path.unlink()
        # The directory cache keys on mtime. Both edits can happen in one filesystem tick.
        os.utime(self.root, ns=(previous, previous + 2_000_000_000))
        row, = sample()["records"]
        self.assertEqual((row["parameter_id"], row["value"]), ("linux.another", "0"))
        self.assertEqual(set(row), {"observed_at","monotonic_ns","target","parameter_id","status","source","value"})

    def test_unknown_parameter_is_not_a_zero(self):
        result = read("linux.not.present", sources=["sysctl"])
        self.assertFalse(result["records"])
        self.assertEqual(result["skipped"][0]["parameter_id"], "linux.not.present")

    def test_discovery_lists_without_reading_sysctl_values(self):
        with patch.object(linux, "text", side_effect=AssertionError("read a file")):
            info = discover(sources=["sysctl"])
        self.assertEqual(list(info["parameters"]), ["linux.future"])
        self.assertNotIn("value", info["parameters"]["linux.future"])

    def test_excludes_symlinks_triggers_and_secret_files(self):
        for name in ("stable_secret", "tcp_fastopen_key"):
            (self.root/name).write_text("fixture")
        (self.root/"link").symlink_to(self.path)
        (self.root/"vm").mkdir()
        (self.root/"vm/stat_refresh").write_text("fixture")
        self.assertEqual(list(discover(sources=["sysctl"])["parameters"]), ["linux.future"])

    def test_empty_and_compound_text(self):
        self.assertEqual(read("linux.future")["records"][0]["value"], "1 2 3")
        self.path.write_text("\n")
        self.assertEqual(read("linux.future")["records"][0]["value"], "")

    def test_permission_error_keeps_other_fields(self):
        (self.root/"other").write_text("ok\n")
        original = linux.text
        def load(p):
            if p == self.path:
                raise PermissionError("fixture")
            return original(p)
        with patch.object(linux, "text", load):
            result = read(sources=["sysctl"])
        self.assertEqual(result["status"], "partial")
        failed, ok = result["records"]
        self.assertEqual(failed["status"], "read_error")
        self.assertNotIn("value", failed)
        self.assertEqual(ok["value"], "ok")

    def test_pid_aliases_read_one_source_once(self):
        (self.root/"kernel").mkdir()
        (self.root/"kernel/pid_max").write_text("12345678901234567890\n")
        with patch.object(linux, "text", wraps=linux.text) as fetch, patch.object(local, "run", side_effect=AssertionError):
            row, = read("linux.kernel.pid_max","pcp.kernel.all.pid_max","node_processes_max_processes")["records"]
        self.assertEqual(fetch.call_count,1)
        self.assertEqual(row["value"], "12345678901234567890")

    def test_shared_table_one_read_and_clock(self):
        with patch.dict(local.TABLES, {"meminfo":"/proc/meminfo"}, clear=True), \
                patch.object(linux, "text", return_value="MemAvailable: 7 kB\nMemFree: 1 kB\n") as read_table:
            rows = read("os.meminfo.MemAvailable", "os.meminfo.MemFree", "pcp.mem.util.available",
                        "node_memory_MemAvailable_bytes", sources=["procfs"])["records"]
        self.assertEqual([row["value"] for row in rows], [7, 1])
        self.assertEqual(len({row["monotonic_ns"] for row in rows}),1)
        self.assertEqual({row["source"]["unit"] for row in rows},{"kB"})
        self.assertEqual(sum(c.args[0]==Path("/proc/meminfo") for c in read_table.call_args_list),1)

    def test_cache_fails_once(self):
        with ExitStack() as stack:
            sample = Round(Options(),stack)
            with patch.object(Path, "read_text", side_effect=PermissionError("fixture")) as fetch:
                for _ in range(2):
                    with self.assertRaises(PermissionError):
                        sample.once("source",self.path.read_text)
                fetch.assert_called_once()

    def test_table_rejects_broken_rows(self):
        with self.assertRaises(ValueError):
            list(local.parse_table("snmp","Tcp: A B\nTcp: 2\n"))

    def test_cgroup_only_skips_external_readers(self):
        with patch.object(local, "run", side_effect=AssertionError), patch.object(linux.targets,"find_cgroup",
                                                                                 side_effect=OSError("unbound")):
            result = read("linux.cgroup.cpu.max")
        self.assertEqual(result["skipped"][0]["scope"],"cgroup")
        self.assertIn("cgroup",result["issues"])

    def test_cgroup_coverage_across_discovery_rounds(self):
        groups = []
        for name in ("front", "back"):
            path = self.root / name
            path.mkdir()
            (path / "cpu.stat").write_text("usage_usec 1\n")
            groups.append(linux.targets.Directory(path, path, {"path": name}, name))
        (groups[0].path / "cpu.max").write_text("max 100000\n")
        (groups[0].path / "memory.current").write_text("42\n")
        self.enterContext(patch.object(linux.cgroups, "select", return_value=groups))
        for mode in ("periodic", "once"):
            scoped = prepare(sources=["cgroup"], discovery=mode, include_prefixes=["linux.cgroup.cpu."])
            dynamic = prepare(sources=["cgroup"], discovery=mode)
            for i in range(2):
                with self.subTest(mode=mode, tick=i):
                    context = scoped()
                    self.assertEqual(context["status"], "partial")
                    self.assertEqual({(r["target"]["instance_id"], r["parameter_id"]): r["status"]
                                      for r in context["records"]}, {
                        ("front", "linux.cgroup.cpu.stat"): "ok",
                        ("back", "linux.cgroup.cpu.stat"): "ok",
                        ("front", "linux.cgroup.cpu.max"): "ok",
                        ("back", "linux.cgroup.cpu.max"): "read_error",
                    })
                    context = dynamic()
                    self.assertEqual(context["status"], "complete")
                    self.assertEqual(len(context["records"]), 4)

    def test_dynamic_ring_fields(self):
        with patch.object(linux,"ring_fields",return_value={"future":7,"rx":8}) as calls:
            sample = read(sources=["ethtool"])
        calls.assert_called_once()
        self.assertEqual([r["value"] for r in sample["records"]],[7,8])

    def test_invalid_selectors(self):
        for opts in (dict(tid=0),dict(sources=["unknown"]),dict(ids=[""])):
            with self.assertRaises(ValueError):
                Options(**opts)


class BatchTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        for name in ("node","pcp-reader"):
            (self.root/name).touch()
        self.enterContext(patch.object(local,"RUNTIME",self.root))

    def test_labels_and_batching(self):
        result = {"samples":[{"value":i,"labels":{"cpu":str(i)}} for i in range(2)],"group":"cpu"}
        with patch.object(local,"node",return_value=({"node_a":result,"node_b":result},{})) as call:
            rows = read("node_a","node_b","os.node.a",labels={"cpu":"1"})["records"]
        call.assert_called_once()
        self.assertEqual(len(rows),2)
        self.assertEqual(len({r["target"]["instance_id"] for r in rows}),1)
        self.assertTrue(all(r["value"] == 1 for r in rows))

    def test_pcp_domain_and_stable_name(self):
        def identity(i):
            return external.identity("pcp","3.42",{"instance":str(i),"name":"/demo"},None)
        self.assertEqual(identity(0)["instance_id"],identity(4)["instance_id"])
        self.assertNotEqual(identity(0)["locator"],identity(4)["locator"])

    def test_provider_alias_alone_selects_same_id_as_full_batch(self):
        name = "kernel.all.intr"
        desc = {name:{"indom":"PM_INDOM_NULL","unit":"count"}}
        item = {name:{"samples":[{"value":14,"labels":{}}]}}
        with patch.object(local,"pcp",side_effect=[desc,item]), patch.object(local,"node",side_effect=AssertionError):
            row, = read("node_intr_total",sources=["node","pcp"])["records"]
        self.assertEqual(row["parameter_id"],"os.kernel.all.intr")

    def test_pcp_round_and_large_value(self):
        desc = {"test.a":{"indom":"3.1","unit":"byte"},"test.b":{"indom":"3.1","unit":"byte"}}
        item = {"samples":[{"labels":{"name":"x"},"value":2**64-1},{"labels":{"name":"y"},"value":None}]}
        with patch.object(local, "pcp",side_effect=[desc,dict.fromkeys(desc,item)]) as call:
            result = read(sources=["pcp"])
        self.assertEqual(call.call_count,2)
        self.assertEqual(len(result["records"]),4)
        self.assertEqual(result["records"][0]["value"],2**64-1)
        self.assertEqual(result["status"],"partial")

    def test_proc_is_opt_in(self):
        with patch.object(local, "pcp",return_value={"proc.fixture":{"indom":"3.1"}}) as call:
            result = read(sources=["pcp"])
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["records"], [])
            self.assertEqual(result["selection"]["discovered_ids"], [])
            call.assert_called_once_with(["--describe"])

    def test_missing_reader_leaves_other_values(self):
        with patch.object(local,"node",side_effect=OSError("fixture")):
            result = read("node_a","os.meminfo.MemFree",sources=["node","procfs"])
        self.assertEqual(result["records"][0]["status"],"ok")
        self.assertEqual(result["issues"],{"node":"fixture"})
        self.assertEqual(len(result["skipped"]),1)

    def test_mount_stack_uses_visible_id_only(self):
        rows = ["11 1 0:2 / /tmp rw - tmpfs none rw\n","12 1 0:3 / /tmp rw - tmpfs none rw\n",
                "13 1 0:2 / /other rw - tmpfs none rw\n"]
        with patch.object(local,"fd_mount_id",return_value=11):
            self.assertEqual(local.visible_mounts(rows),rows[0]+rows[2])
        with patch.object(local,"fd_mount_id",side_effect=PermissionError):
            self.assertIsNone(local.visible_mounts(rows))
