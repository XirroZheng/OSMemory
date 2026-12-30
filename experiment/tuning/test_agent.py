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
        with patch.object(agent, "effect", return_value=[0, 0, 0]):
            self.assertEqual(agent.summary(rows)["counts"]["given"]["retrieved"], 1)
        (self.out / "locked.json").write_text("[]")
        with self.assertRaisesRegex(ValueError, "lock"):
            agent.run(self.out, jobs, {})
