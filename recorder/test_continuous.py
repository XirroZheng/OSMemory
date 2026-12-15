from argparse import Namespace
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from collection import Options
from recorder import continuous, schedule
from memory import store as memory
from snapshot import store as snapshots


class ContinuousTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.args = Namespace(store=self.root / "archive", memory_db=self.root/"memory.db", experiment="test",
                              min_free_mib=1, options=Options(("os.meminfo.MemAvailable",)))

    def test_schedule_selection(self):
        self.assertEqual(schedule.cadence_groups([], [], []), {"fast": set()})
        self.assertEqual(schedule.cadence_groups(["a","b"], [], ["b"]), {"fast":{"a"},"slow":{"b"}})
        with self.assertRaises(ValueError):
            schedule.cadence_groups(["a"], ["a"], ["a"])

    def test_default_deadlines_and_cooperative_stop(self):
        now = [0]
        stop = [False]
        def sleep(delay):
            now[0] += round(delay * 1e9)
        ticks = schedule.rounds({"fast": (), "slow": ()}, {"fast":30,"slow":300}, None,
                                clock=lambda:now[0],sleep=sleep,stopped=lambda:stop[0])
        groups = [next(ticks)[1] for _ in range(11)]
        self.assertEqual(groups, [["fast","slow"]] + [["fast"]]*9 + [["fast","slow"]])
        stop[0] = True
        self.assertEqual(list(ticks), [])

    def test_disk_pause_restart_and_recovery(self):
        usage = shutil.disk_usage("/")
        low = usage._replace(free=1)
        def exercise(args,publish,**kwargs):
            for i in range(1,4):
                info = {"run_id":"test","trigger":"timer","mode":"pull","round":i,"due_groups":["slow","fast"],
                        "missed_ticks":{"slow":0,"fast":0}}
                with patch.object(shutil,"disk_usage",return_value=low if i==1 else usage):
                    publish(args,collection_info=info)
        with patch.object(schedule,"watch",exercise):
            continuous.run(self.args)
            continuous.run(self.args)
        items = memory.list_snapshots(self.args.memory_db)
        self.assertEqual(len(items),4)
        paths=[Path(r["source_dir"]) for r in items]
        first, second, third, fourth = [snapshots.load_context(p)[0] for p in paths]
        self.assertEqual(first["collection"]["omitted_low_space"], {"slow":1,"fast":1})
        self.assertEqual(third["collection"]["previous_snapshot"]["snapshot_id"], second["snapshot_id"])
        copy = shutil.copytree(paths[1],self.root/"standalone"/paths[1].name)
        self.assertEqual(snapshots.load_context(copy)[0], second)
        self.assertEqual(memory.rebuild(self.args.memory_db,self.args.store)["inserted"],4)
        self.assertEqual(memory.delete_experiment(self.args.memory_db,"test",self.args.store)["deleted_snapshots"],4)

    def test_coalesce_due_and_skip_overruns(self):
        now = [0]
        def sleep(s):
            now[0] += round(s * 1e9)
        groups = schedule.cadence_groups(["a", "b"], slow_ids=["b"])
        periods = {"fast": 1, "slow": 3}
        ticks = schedule.rounds(groups, periods, 4, clock=lambda: now[0], sleep=sleep)
        self.assertEqual(next(ticks)[1], ["fast", "slow"])
        self.assertEqual(next(ticks)[1], ["fast"])
        self.assertEqual(next(ticks)[1], ["fast"])
        self.assertEqual(next(ticks)[1], ["fast", "slow"])
        now[0] = 0
        ticks = schedule.rounds(groups, periods, 2, clock=lambda: now[0], sleep=sleep)
        next(ticks)
        now[0] = 3_500_000_000
        _, ready, offset, missed = next(ticks)
        self.assertEqual((ready, offset, missed), (["fast"], {"fast": 4_000_000_000}, {"fast": 3}))

