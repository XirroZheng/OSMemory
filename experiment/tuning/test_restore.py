import json
from unittest import TestCase
from unittest.mock import patch

from retrieval.tuning import aggregate

from . import measure, test_measure
from .protocol import config_id
from .restore import KEYS, build


class RestoreTest(TestCase):
    def setUp(self):
        fixture = test_measure.LiveTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with patch.object(measure.time, "sleep"), measure.live(fixture.args) as take:
            self.samples = [take(1, "R21", 96000, 0, i, 13) for i in range(6)]
        bank = aggregate(self.samples, config_key=config_id, blocks=(1,))
        self.ask = build(fixture.args.output, "redis", bank)["R21"]
        self.sid = self.samples[3].after
        self.answer = "FINAL=5000 10000 100 " + self.sid

    def test_history_only_authorized_and_citation_requires_both_values(self):
        for arm in ("raw", "memory"):
            prompt, tools, grade = self.ask(arm)
            self.assertNotIn(self.sid, prompt)
            tools = tools.for_question()
            replies = []
            for i, k in enumerate(KEYS):
                r = tools.invoke("get_history", json.dumps({"parameter_ids": [k]}))
                self.assertEqual(tools.snapshot_ids(r)[-2:], [self.sid, self.samples[4].before])
                self.assertEqual(len(tools.snapshot_ids(r)), 9)
                replies.append(r)
                self.assertEqual(grade(self.answer, replies)["grounded"], i)
            if arm == "memory":
                for bad in [self.samples[4].after, self.samples[5].before]:
                    reply = tools.invoke("get_snapshot", json.dumps({"snapshot_id": bad, "parameter_ids": KEYS}))
                    self.assertEqual(reply["status"], "error")

    def test_contrasts(self):
        prompt, tools, grade = self.ask("table")
        self.assertNotIn(self.sid, prompt)
        reply = tools.invoke("recent_trials", "{}")
        self.assertEqual(grade(self.answer, [reply])["grounded"], 1)
        self.assertEqual(grade(self.answer.replace(self.sid, self.samples[2].after), [reply])["supported"], 0)
        prompt, tools, grade = self.ask("given")
        self.assertIn(self.sid, prompt)
        self.assertEqual(grade(self.answer, [])["grounded"], 1)
        prompt, tools, grade = self.ask("current")
        self.assertNotIn(self.sid, prompt)
        self.assertIsNone(tools)
        self.assertEqual(grade(self.answer, [])["supported"], 0)
        self.assertEqual(grade("FINAL=UNKNOWN", [])["abstained"], 1)
        self.assertEqual(grade("", [])["success"], 0)
