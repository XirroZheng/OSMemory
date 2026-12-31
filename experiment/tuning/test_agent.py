import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from client import ToolCall, Turn

from . import agent, agent_tuning
from .protocol import REF
from .test_recall import grid
from .test_replay import client


class AgentTest(TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(TemporaryDirectory()))
        traffic = {"R21": (110, 50, 1), "R22": (90, 10, 0), "R23": (120, 5, 0)}
        self.a = grid("A", traffic)
        self.b = grid("B", traffic)["R21"]
        self.build = agent_tuning.build(self.a, self.b, 1)
        self.labels = agent_tuning.menu_labels("agent-redis-R21-1")

    def test_scope_and_exposure(self):
        for arm in agent.ARMS:
            prompt, tools, grade = self.build(arm)
            self.assertNotIn("R21", prompt)
            self.assertEqual(tools.invoke("history", '{"source":"R21"}')["status"], "error")
            state = tools.invoke("history", '{"source":"state"}')
            self.assertEqual(state["status"] == "ok", arm == "memory")
            label = self.labels[0]
            self.assertNotIn(self.labels[REF], tools.samples)
            self.assertEqual(grade("FINAL=" + label + "@NOW", [])["supported"], 0)
            args = json.dumps(dict(label=label))
            reply = tools.invoke("measure", args)
            self.assertEqual(grade("FINAL=" + label + "@NOW", [reply])["supported"], 1)
            self.assertEqual(tools.invoke("measure", args)["status"], "error")
            self.assertEqual(tools.for_question().invoke("measure", args), reply)
        _, table, _ = self.build("table")
        self.assertNotIn("pressure_pct", str(table.invoke("history", '{"source":"nearest"}')))
        _, raw, _ = self.build("raw")
        self.assertEqual(len(raw.invoke("history", '{"source":"R22"}')["data"]["rows"]), 15)

    def test_real_tool_loop_and_offline_evidence_reconstruction(self):
        path = self.out / "record.json"
        model = client("m", "")
        model.turn.side_effect = [
            Turn("m", "", calls=(ToolCall("a", "history", '{"source":"R22"}'),)),
            Turn("m", "", calls=(ToolCall("b", "measure", json.dumps({"label": self.labels[1]})),)),
            Turn("m", f"FINAL={self.labels[1]}@NOW"),
        ]
        row = agent.session(path, self.build, "memory", model)
        self.assertEqual((row["tests"], row["calls"], row["supported"]), (2, 2, 1))
        self.assertEqual(row, agent.session(path, self.build, "memory", None))
        agent.score(row, self.b)
        self.assertEqual((row["success"], row["saw_good_winner"]), (1, 0))
        log = json.loads(path.read_text())
        log["attempts"][0]["calls"][0]["reply"]["data"]["source"] = "R21"
        path.write_text(json.dumps(log))
        with self.assertRaisesRegex(ValueError, "tool evidence"):
            agent.session(path, self.build, "memory", None)

    def test_resume_keeps_isolated_sessions_and_rejects_changed_lock(self):
        model = client("m", "")
        model.turn.return_value = Turn("m", f"FINAL={self.labels[REF]}@NOW")
        jobs = {("tune", "redis", "R21", 1): self.build}
        rows = agent.run(self.out, jobs, {}, model)
        self.assertEqual(agent.run(self.out, jobs, {}, model), rows)
        self.assertEqual(model.turn.call_count, 5)
        self.assertTrue(all(not call.kwargs["history"] for call in model.turn.call_args_list))
        for row in rows:
            agent.score(row, self.b)
        self.assertEqual(agent.summary(rows)["counts"]["given"]["retrieved"], 1)
        for row in rows:
            row["success"] = int(row["arm"] == "memory")
        self.assertEqual(agent.summary(rows)["memory_minus"]["table"]["delta_and_interval_pp"],
                         [100, 100, 100])
        (self.out / "locked.json").write_text("[]")
        with self.assertRaisesRegex(ValueError, "lock"):
            agent.run(self.out, jobs, {})

    def test_intervals_keep_observed_workloads_and_all_blocks_within_service(self):
        changes = {(s, w, b): d for s, w, pair in (
            ("redis", "R21", (1, 0)), ("redis", "R22", (-1, 0)), ("nginx", "R21", (1, 1))
        ) for b, d in enumerate(pair)}
        self.assertEqual(agent.effect(changes), [33.33, 0, 66.67])
        changes.popitem()
        with self.assertRaisesRegex(ValueError, "block counts"):
            agent.effect(changes)

    def test_tool_batch_over_budget_is_not_evidence(self):
        model = client("m", "")
        model.turn.return_value = Turn("m", "", tuple(
            ToolCall(w, "history", json.dumps({"source": w})) for w in ("R22", "R23")
        ))
        from interface.output import wire
        _, tools, _ = self.build("memory")
        one = len(wire(tools.invoke("history", '{"source":"R22"}')))
        with patch.object(agent, "BUDGET", agent.Budget(max_tool_bytes=one)):
            row = agent.session(self.out / "budget.json", self.build, "memory", model)
        self.assertEqual((row["stop"], row["calls"], row["retrieved"]), ("byte_limit", 2, 0))

    def test_main_with_real_load_grids_pilot_resume_and_offline_score(self):
        from . import dataset, measure, protocol, replay, reuse, test_measure

        fixture = test_measure.LiveTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        ab, c = self.out / "ab", self.out / "c"
        for module in (agent, replay, reuse):
            self.enterContext(patch.object(module, "SERVICES", ("redis",)))
        # Reduce only the menu size. Keep real archives, all workloads, five blocks and the CLI.
        configs = (0, 1, REF)
        self.enterContext(patch.object(dataset, "GRID", configs))
        self.enterContext(patch.object(measure.time, "sleep"))
        for seed, (root, stage) in enumerate(((ab, "matrix"), (ab, "validation"), (c, "validation"))):
            args = fixture.args
            args.output = root / "redis" / stage
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.seed, args.mode = seed, stage
            with measure.live(args) as take:
                for block in protocol.BLOCKS[stage]:
                    for task, rate, burst in protocol.workloads(stage, args.cap):
                        for i in configs:
                            take(block, task, rate, burst, i, seed)

        def turn(prompt, *, tools, history, **kwargs):
            if "history" in {t["name"] for t in tools} and not history:
                options = next(t for t in tools if t["name"] == "history")
                sources = options["parameters"]["properties"]["source"]["enum"]
                self.assertEqual(len([w for w in sources if w.startswith("R")]), len(protocol.TEST) - 1)
                source = "state" if "state" in sources else sources[0]
                return Turn("m", "", (ToolCall("q", "history", json.dumps({"source": source})),))
            if "Current reference" in prompt:
                label = prompt.split("Current reference ")[1].split()[0]
                return Turn("m", f"FINAL={label}@NOW")
            return Turn("m", "FINAL=UNKNOWN")

        model = client("m", "")
        model.turn.side_effect = turn
        out = self.out / "sessions"
        argv = [str(ab), str(out), "--blocks", "1"]
        with patch.object(agent, "load_model", return_value=model):
            agent.main(argv + ["--pilot"])
            self.assertFalse((out / "locked.json").exists())
            self.assertEqual(len(json.loads((out / "pilot.json").read_text())), 10)
            with self.assertRaisesRegex(ValueError, "inputs changed"):
                agent.main([str(ab), str(out)])
            agent.main(argv)
        self.assertEqual(sum(not call.kwargs["history"] for call in model.turn.call_args_list), 80)
        with patch.object(agent, "load_model", side_effect=AssertionError):
            agent.main(argv + ["--heldout", str(c)])
        report = json.loads((out / "summary.json").read_text())
        self.assertEqual(report["restore"]["n"], 8)
        self.assertEqual(report["tune"]["counts"]["memory"]["retrieved"], 8)
        self.assertEqual(report["tune"]["counts"]["current"]["success"], 8)
