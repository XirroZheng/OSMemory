"""Drive the live loop against files instead of changing any real cgroup."""

import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from client import ModelError
from collection import cgroups, targets
from memory import MemoryReader
from retrieval.tuning import aggregate

from . import deployment, measure, online
from .protocol import BLOCKS, OBJECTIVE, config_id, trial_digest, workloads


class LiveTests(TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory()))
        self.args = SimpleNamespace(
            output=base / "run",
            mode="online",
            service="redis",
            cap=200000,
            seed=3,
            binary=Path(__file__),
            load=Path(__file__),
            warm=1,
            seconds=4,
        )
        groups = [base / g for g in ("driver", "foreground", "batch")]
        for g in groups:
            g.mkdir()
            (g / "cpu.max").write_text("max 100000")
            (g / "cpu.weight").write_text("100")
            (g / "cpu.pressure").write_text("some total=0")
            (g / "cpu.stat").write_text("nr_periods 0\nnr_throttled 0")
        bound = [targets.Directory(g, g, {"path": str(g)}, g.name) for g in groups[1:]]
        self.enterContext(patch.object(cgroups, "select", return_value=bound))
        self.enterContext(patch.object(measure, "cpu_groups", return_value=groups))
        self.enterContext(patch.object(measure.services, "version", return_value="test"))
        self.enterContext(patch.object(measure.services, "start", side_effect=lambda *a: (a[-1](), "sock")))
        self.proc = self.enterContext(patch.object(measure.sp, "Popen")).return_value.__enter__.return_value
        self.proc.poll.return_value = None
        self.enterContext(redirect_stdout(StringIO()))
        self.calls = []

        def command(*args):
            if args[0] != self.args.load:
                return ""
            if args[0] == self.args.load:
                self.calls.append(args[-4:])
                (groups[1] / "cpu.stat").write_text(f"nr_periods {len(self.calls)}\nnr_throttled 0")
            return json.dumps(
                {
                    "n": int(args[-4]) * int(args[-1]),
                    "late": 0,
                    "p99": 2,
                    "send99": 1,
                    "progress": [3800],
                    "elapsed_s": 9,
                }
            )

        self.enterContext(patch.object(measure, "command", side_effect=command))

    def test_isolated_writes_visible_before_next_decision(self):
        out = self.args.output
        with measure.live(self.args) as take:
            with self.assertRaises(ValueError):
                take(0, "R21", 96000, 0, -1, 13)
            a = take(0, "R21", 96000, 0, 35, 13, prior=(160000, 1))
            self.assertEqual(
                self.calls,
                [
                    ("160000", "1", "13", "4"),
                    ("96000", "0", "13", "1"),
                    ("96000", "0", "13", "4"),
                ],
            )
            b = take(1, "R21", 96000, 0, 32, 14, root=out / "arm")
            self.assertEqual([config_id(x.trial.settings) for x in (a, b)], [35, 32])
            for store, saved in (("memory", a), ("arm", b)):
                reader = MemoryReader(out / store)
                self.assertEqual(
                    reader.trials(experiment="redis", workloads=["R21"], objective=OBJECTIVE), [saved]
                )
        self.assertEqual(self.proc.terminate.call_count, 2)
        rows = [json.loads(line) for line in (out / "rows.jsonl").read_text().splitlines()]
        self.assertEqual([r["store"] for r in rows], ["memory", "arm"])
        self.assertEqual(rows[1]["snapshots"], [b.before, b.after])
        env = json.loads((out / "environment.json").read_text())
        self.assertEqual(env["trials"], {"R21": trial_digest([a, b])})
        with self.assertRaises(FileExistsError), measure.live(self.args):
            self.fail("overwrote a completed session")

    def test_closed_loop_deploys_from_own_trials_then_replays_without_model(self):
        out, task = self.args.output, "R21"
        case = out / task
        request = {
            "expected_model": "mock",
            "instructions": online.INSTRUCTIONS,
            "stream": True,
            "timeout": 1,
        }
        plan = {"service": "redis", "cap": self.args.cap, "seed": 3, "request": request}

        def answer(prompt, **kwargs):
            allowed = prompt.split("Allowed labels: ")[1].splitlines()[0].split()
            # Test the first available option, then deploy the first trial (not the last).
            label = allowed[0]
            if len(allowed) == 5:
                label = [line[:3] for line in prompt.splitlines() if line[:3] in allowed][1]
            return {"model": "mock", "raw": label, "finish": "stop"}

        def execute(*args, root, **kwargs):
            self.assertEqual((case / "deployment.json").exists(), root == case / "blind")
            return take(*args, root=root, **kwargs)

        with patch.object(measure.time, "sleep"), measure.live(self.args) as take:
            prior = [
                take(b, name, rate, burst, i, 100 + b)
                for i, (name, rate, burst) in enumerate(workloads("sources", self.args.cap))
                for b in BLOCKS["sources"]
            ]
            sources = aggregate(prior, config_key=config_id, blocks=BLOCKS["sources"])
            actual = Mock(side_effect=execute)
            lock = online.episode(out, task, plan, sources, actual, SimpleNamespace(complete_text=answer))

        self.assertEqual(lock["failures"], {})
        (initial,) = online.read(case / "start", "redis", task)
        for arm, expected in (("current", []), ("near", ["R1"]), ("far", ["R4"])):
            own = online.read(case / arm, "redis", task)
            self.assertEqual([x.trial.block for x in own], [1, 2, 3, 4])
            self.assertEqual(lock["deploy"][arm], config_id(own[0].trial.settings))
            for step in range(1, 6):
                evidence = json.loads((case / f"{arm}-{step}.json").read_text())["evidence"]
                self.assertEqual([r["source"] for r in evidence["source"]], expected)
                self.assertEqual(
                    [r["trial"] for r in evidence["measured"]],
                    [x.trial.trial_id for x in [initial, *own][:step]],
                )
        blind = online.read(case / "blind", "redis", task)
        pool = set(lock["deploy"].values()).union(*lock["tried"].values())
        self.assertCountEqual(
            [(x.trial.block, config_id(x.trial.settings)) for x in blind],
            [(block, i) for block in online.BLOCK_IDS for i in pool],
        )
        replay = Mock()
        self.assertEqual(online.episode(out, task, plan, sources, replay, None), lock)
        self.assertEqual(replay.call_args_list, actual.call_args_list)
        # Replay only the online windows, using the fixture trials as the prior bank.
        source_env = {"cap": self.args.cap}
        plan.update(
            tasks=[task],
            steps=online.STEPS,
            arms=online.ARMS,
            blocks=online.BLOCK_IDS,
            source_digest=online.digest(source_env),
        )
        online.save(out / "plan.json", plan)
        rows = out / "rows.jsonl"
        rows.write_text("".join(rows.read_text().splitlines(keepends=True)[len(prior) :]))
        with (
            patch.object(deployment, "TEST", (task,)),
            patch.object(deployment, "source_bank", return_value=(sources, source_env)),
        ):
            _, results = deployment.audit(out, None)
            self.assertEqual(len(results), 6)
            self.assertTrue(all(r["passing_windows"] == 5 for r in results))
            rows.write_text(rows.read_text().replace('"seed": 3,', '"seed": 4,', 1))
            with self.assertRaisesRegex(ValueError, "schedule"):
                deployment.audit(out, None)
        changed = case / "near-2.json"
        changed.write_text(json.dumps({**json.loads(changed.read_text()), "prompt": "changed"}))
        with self.assertRaisesRegex(ValueError, "decision replay"):
            online.episode(out, task, plan, sources, replay, None)

    def test_ladder_keeps_failing_window_and_exits(self):
        self.args.mode = "ladder"
        measure.run(self.args)
        row = json.loads((self.args.output / "rows.jsonl").read_text())
        self.assertEqual(row["rate"], 10000)
        self.assertNotIn("store", row)

    def test_scoring_feasibility_and_tie_boundary(self):
        def measured(ms, ontime=100, batch=3600):
            return {"p99_ms": ms, "ontime_pct": ontime, "batch_p05": batch}

        compare = deployment.compare
        self.assertEqual(compare(measured(1), measured(1.05)), "tie")
        self.assertEqual(compare(measured(1), measured(1.051)), "win")
        self.assertEqual(compare(measured(2), measured(1)), "loss")
        self.assertEqual(compare(measured(2, 99, 3500), measured(1, 98)), "win")
        self.assertEqual(compare(measured(2, 98), measured(1, 100, 3499)), "tie")

    def test_no_decision_fallback_on_service_rejection(self):
        model = Mock()
        path = self.args.output.parent / "failure.json"
        request = {"expected_model": "mock", "instructions": "test", "stream": True, "timeout": 1}
        model.complete_text.side_effect = ModelError("http_error", 402)
        with self.assertRaisesRegex(RuntimeError, "HTTP 402"):
            online.decide(path, ("query", {"A01": 0}, {}), request, model)
        self.assertEqual(model.complete_text.call_count, 1)
        self.assertEqual(json.loads(path.read_text())["attempts"][0]["reply"]["status"], 402)

    def test_unmeasured_deployment_is_refused_even_on_retry(self):
        model = Mock()
        model.complete_text.return_value = {"model": "mock", "raw": "FINAL=A11", "finish": "stop"}
        path = self.args.output.parent / "attempt.json"
        request = {"expected_model": "mock", "instructions": "test", "stream": True, "timeout": 1}
        query = ("deploy", {"A01": 0, "A02": 1}, {})
        self.assertIsNone(online.decide(path, query, request, model))
        self.assertEqual(model.complete_text.call_count, 2)
        self.assertIsNone(online.decide(path, query, request, None))
