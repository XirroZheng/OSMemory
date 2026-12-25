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

from . import deployment, measure, online, paired
from . import replay as replay_study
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

    def test_shared_trials_isolated_deployments_and_replay(self):
        out, task = self.args.output, "R31"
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
                current = prompt.split("physical trials in order:")[1]
                label = [line[:3] for line in current.splitlines() if line[:3] in allowed][1]
            return {"model": "mock", "raw": label, "finish": "stop"}

        def execute(*args, root, **kwargs):
            self.assertEqual((case / "deployment.json").exists(), root == case / "blind")
            return take(*args, root=root, **kwargs)

        with patch.object(measure.time, "sleep"), measure.live(self.args) as take:
            prior = [
                take(b, name, rate, burst, i, 100 + b)
                for name, rate, burst in workloads("sources", self.args.cap)
                for i in range(36)
                if name == "R1" or i == 0
                for b in BLOCKS["sources"]
            ]
            sources = aggregate(prior, config_key=config_id, blocks=BLOCKS["sources"])
            actual = Mock(side_effect=execute)
            lock = online.episode(out, task, plan, sources, actual, SimpleNamespace(complete_text=answer))

        self.assertEqual(lock["failures"], {})
        search = online.read(case / "search", "redis", task)
        self.assertEqual([x.trial.block for x in search], list(range(5)))
        self.assertEqual(lock["tried"], [config_id(s.trial.settings) for s in search[1:]])
        ids = [s.trial.trial_id for s in search]
        for step in range(1, 5):
            evidence = json.loads((case / f"search-{step}.json").read_text())["evidence"]
            self.assertEqual(evidence["source"], [])
            self.assertEqual([r["trial"] for r in evidence["measured"]], ids[:step])
        arms = {}
        for arm, rows in (("current", 0), ("near", 1), ("median", 5), ("repeat", 5)):
            self.assertEqual(lock["deploy"][arm], lock["tried"][0])
            arms[arm] = json.loads((case / f"{arm}.json").read_text())
            evidence = arms[arm]["evidence"]
            self.assertEqual([r["source"] for r in evidence["source"]], ["R1"] * rows)
            self.assertEqual([r["trial"] for r in evidence["measured"]], ids)
            self.assertEqual("individual p99_ms" in arms[arm]["prompt"], arm == "repeat")
        self.assertEqual(arms["median"]["evidence"], arms["repeat"]["evidence"])
        self.assertCountEqual(
            [r["config"] for r in arms["median"]["evidence"]["source"]],
            [0, *lock["tried"]],
        )
        blind = online.read(case / "blind", "redis", task)
        pool = set(lock["deploy"].values()).union(lock["tried"])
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
            switches=online.SWITCHES,
            steps=online.STEPS,
            arms=online.ARMS,
            blocks=online.BLOCK_IDS,
            source_digest=online.digest(source_env),
        )
        online.save(out / "plan.json", plan)
        manifest = out / "environment.json"
        env = json.loads(manifest.read_text())
        env["trials"] = {task: env["trials"][task]}
        manifest.write_text(json.dumps(env))
        rows = out / "rows.jsonl"
        rows.write_text("".join(rows.read_text().splitlines(keepends=True)[len(prior) :]))
        with (
            patch.object(deployment, "TEST", (task,)),
            patch.object(deployment, "source_bank", return_value=(sources, source_env)),
        ):
            with (
                patch.object(replay_study, "TEST", (task,)),
                patch.object(replay_study, "source_bank", return_value=(sources, source_env)),
                patch.object(replay_study, "read", wraps=online.read) as reads,
            ):
                queries = replay_study.inputs([out], out)
                reads.assert_called_once_with(case / "search", "redis", task)
                for (*_, arm), (text, allowed, evidence) in queries.items():
                    self.assertEqual(text, arms[arm]["prompt"])
                    self.assertEqual(evidence, arms[arm]["evidence"])
                    self.assertEqual(len(allowed), 5)
            _, results = deployment.audit(out, None)
            self.assertEqual(len(results), 8)
            self.assertTrue(all(r["passing_windows"] == 5 for r in results))
            decision = case / "median.json"
            original = decision.read_text()
            altered = json.loads(original)
            altered["attempts"][0]["reply"]["seconds"] = 3600
            decision.write_text(json.dumps(altered))
            with self.assertRaisesRegex(ValueError, "overlaps"):
                deployment.audit(out, None)
            decision.write_text(original)
            original = rows.read_text()
            first, rest = original.split("\n", 1)
            changed = json.loads(first)
            changed["batch"]["nr_periods"] += 1
            rows.write_text(json.dumps(changed) + "\n" + rest)
            with self.assertRaisesRegex(ValueError, "counter delta"):
                deployment.audit(out, None)
            rows.write_text(original.replace('"seed": 3,', '"seed": 4,', 1))
            with self.assertRaisesRegex(ValueError, "schedule"):
                deployment.audit(out, None)
        changed = case / "repeat.json"
        changed.write_text(json.dumps({**json.loads(changed.read_text()), "prompt": "changed"}))
        with self.assertRaisesRegex(ValueError, "decision replay"):
            online.episode(out, task, plan, sources, replay, None)

    def run_recurrence(self, failures=()):
        from . import recurrence as r
        from .protocol import TRAIN
        from .test_decision import CAP, samples

        def grouped(stage, tasks):
            return aggregate(samples(stage, tasks), config_key=config_id, blocks=BLOCKS[stage])

        self.args.cap = CAP
        out, task = self.args.output, "R21"
        case = out / task
        sources = grouped("sources", TRAIN)
        past = grouped("matrix", [task])

        def model(name, reverse):
            def answer(prompt, **kwargs):
                options = prompt.split("Allowed labels: ")[1].splitlines()[0].split()
                recommendation = next((x[1:4] for x in prompt.splitlines() if x.startswith("*A")), None)
                if recommendation in options:
                    label = recommendation
                else:
                    label = options[-1 if reverse else 0]
                return {"model": name, "raw": label, "finish": "stop"}

            return SimpleNamespace(
                model=name,
                complete_text=answer,
                protocol="chat_completions",
                endpoint_sha256="example",
                reasoning_effort=None,
            )

        clients = {"first": model("a", False), "second": model("b", True)}
        plan = {
            "tasks": [task],
            "service": "redis",
            "cap": self.args.cap,
            "seed": self.args.seed,
            "models": r.requests(clients),
        }

        def execute(*args, root, **kwargs):
            self.assertEqual((case / "deployment.json").exists(), root == case / "blind")
            take(*args, root=root, **kwargs)

        def decide(path, query, request, client):
            if path.stem in failures:
                client = Mock()
                client.complete_text.side_effect = ModelError("http_error", 400)
            return online.decide(path, query, request, client)

        with (
            patch.object(r, "decide", decide),
            patch.object(measure.time, "sleep"),
            measure.live(self.args) as take,
        ):
            online.save(out / "plan.json", plan)
            lock = r.episode(out, task, plan, sources, past[task], execute, clients)
        self.enterContext(patch.object(r, "study", return_value=(plan, sources, past, {})))
        return case, lock, clients

    def test_failed_request_stops_only_its_route_and_keeps_the_attempts(self):
        from . import recurrence as r

        case, lock, _ = self.run_recurrence({"first.fixed-2", "second.untried-5"})
        self.assertEqual(lock["failures"], {"first.fixed": 2, "second.untried": 5})
        self.assertEqual(len(lock["tried"]["first.fixed"]), 1)
        self.assertFalse((case / "first.fixed-3.json").exists())
        self.assertEqual(len(lock["deploy"]), 4)
        _, rows = r.audit(case.parent, None)
        records = {row["profile"] + "." + row["arm"]: row for row in rows}
        self.assertIsNone(records["first.current"]["vs_fixed"])
        self.assertEqual(records["second.untried"]["failed_at"], 5)
        self.assertNotIn("deploy", records["first.fixed"])
        failed = case / "first.fixed-2.json"
        data = json.loads(failed.read_text())
        data["attempts"][-1]["reply"]["seconds"] = 10000
        failed.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "overlaps"):
            r.audit(case.parent, None)

    def test_live_recurrence_isolates_models_and_trials_and_replays_all_decisions(self):
        from . import recurrence as r

        case, lock, clients = self.run_recurrence()
        out, task = case.parent, case.name
        labels = online.menu_labels(self.args.seed)
        self.assertEqual(len(lock["tried"]), 6)
        self.assertNotEqual(lock["tried"]["first.current"], lock["tried"]["second.current"])
        initial = online.read(case / "start", "redis", task)
        seen = set()
        for key, route in lock["tried"].items():
            profile, arm = key.split(".")
            own = online.read(case / key, "redis", task)
            self.assertEqual([config_id(s.trial.settings) for s in own], route)
            ids = {s.trial.trial_id for s in own}
            self.assertTrue(ids.isdisjoint(seen))
            seen.update(ids)
            for step in range(1, 6):
                record = json.loads((case / f"{key}-{step}.json").read_text())
                self.assertEqual(record["attempts"][0]["reply"]["model"], clients[profile].model)
                evidence = record["evidence"]
                allowed = record["prompt"].split("Allowed labels: ")[1].splitlines()[0].split()
                self.assertEqual(
                    [x["trial"] for x in evidence["measured"]],
                    [s.trial.trial_id for s in initial + own[: step - 1]],
                )
                if step == 5 or arm == "current":
                    self.assertEqual(evidence["source"], [])
                else:
                    (row,) = evidence["source"]
                    self.assertEqual(len(row["trials"]), 5)
                    self.assertEqual(row["config"], lock["rule"][0 if arm == "fixed" else step - 1])
                    self.assertEqual(labels[row["config"]] in allowed, arm == "untried" or step == 1)
        blind = online.read(case / "blind", "redis", task)
        candidates = {lock["start"], *lock["rule"]}.union(*lock["tried"].values())
        self.assertEqual(len(blind), 5 * len(candidates))
        service, rows = r.audit(out, None)
        self.assertEqual((service, len(rows)), ("redis", 7))
        self.assertTrue(all(row["worst_ms"] == 2 and row["losses"] == 0 for row in rows))
        secret = case / "first.untried-2.json"
        record = json.loads(secret.read_text())
        record["evidence"]["source"][0]["config"] = lock["start"]
        secret.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "decision replay"):
            r.audit(out, None)

    def test_ignored_recommendation_remains_eligible_until_tried(self):
        from .recurrence import recommendation_use

        route, ranked = [8, 3, 1, 2], [3, 2, 1, 4]
        self.assertEqual(
            list(recommendation_use("untried", route, ranked)),
            ["ignored", "followed", "ignored", "followed"],
        )
        self.assertEqual(
            list(recommendation_use("fixed", route, ranked)),
            ["ignored", "followed", "already_tried", "already_tried"],
        )

    def test_all_targets_are_held_out_and_balanced(self):
        previous = {
            (rate, pattern) for stage in ("sources", "matrix") for _, rate, pattern in workloads(stage, 100)
        }
        targets = [(rate, pattern) for _, rate, pattern in online.SWITCHES.values()]
        self.assertCountEqual(targets, [(r, p) for r in (56, 74) for p in range(3)])
        self.assertTrue(previous.isdisjoint(targets))

    def test_selector_sees_only_displayed_precision(self):
        metrics = {"p99_ms": 1.0000499, "ontime_pct": 98.9999, "batch_p05": 3500}
        self.assertEqual(online.displayed_rank(metrics), (0, 1))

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

    def test_gateway_backoff_keeps_the_prompt_and_first_valid_choice(self):
        model = Mock()
        query = ("frozen", {"A01": 0}, {})
        request = {
            "expected_model": "mock",
            "instructions": "test",
            "stream": True,
            "timeout": 1,
            "transport_waits": [30, 120, 300],
        }
        path = self.args.output.parent / "outage.json"
        model.complete_text.side_effect = [
            ModelError("http_error", 400),
            ModelError("http_error", 502),
            {"model": "mock", "raw": "A01", "finish": "stop"},
        ]
        with patch.object(online.time, "sleep") as wait:
            self.assertEqual(online.decide(path, query, request, model), 0)
            self.assertEqual(online.decide(path, query, request, None), 0)
            self.assertEqual([c.args[0] for c in wait.call_args_list], [30, 120])
        self.assertEqual([c.args[0] for c in model.complete_text.call_args_list], ["frozen"] * 3)
        path = path.with_name("invalid.json")
        model.complete_text.side_effect = [
            {"model": "mock", "raw": "A02", "finish": "stop"},
            ModelError("timeout"),
            {"model": "mock", "raw": "A02", "finish": "stop"},
        ]
        with patch.object(online.time, "sleep"):
            self.assertIsNone(online.decide(path, query, request, model))
        self.assertIsNone(online.decide(path, query, request, None))

    def test_unmeasured_deployment_is_refused_even_on_retry(self):
        model = Mock()
        model.complete_text.return_value = {"model": "mock", "raw": "FINAL=A11", "finish": "stop"}
        path = self.args.output.parent / "attempt.json"
        request = {"expected_model": "mock", "instructions": "test", "stream": True, "timeout": 1}
        query = ("deploy", {"A01": 0, "A02": 1}, {})
        self.assertIsNone(online.decide(path, query, request, model))
        self.assertEqual(model.complete_text.call_count, 2)
        self.assertIsNone(online.decide(path, query, request, None))


class PairedTests(TestCase):
    def test_returning_workload_pairs_models_before_resampling_switches(self):
        from . import recurrence as r

        rows = []
        for service in r.SERVICES:
            for task in r.TEST:
                for model in ("a", "b", "rule"):
                    for arm in ("top4",) if model == "rule" else r.ARMS:
                        latency = (2 if model == "a" else 8) if arm == "untried" else 8
                        rows.append(
                            {
                                "service": service,
                                "task": task,
                                "profile": model,
                                "arm": arm,
                                "deploy": 1,
                                "current_min": 1,
                                "recommendations": ["followed"] * 4 if arm in ("fixed", "untried") else [],
                                "worst_ms": latency,
                                "geomean_ms": latency,
                                "observed_worst_ms": latency,
                                "p99_ms": 1,
                                "feasible": 1,
                                "losses": 0,
                                "violations": 0,
                                "infeasible": 0,
                                "vs_best": "tie",
                                "vs_rule": "tie",
                                "vs_current": "tie",
                                "vs_fixed": "tie",
                            }
                        )
        report = r.summary(rows)
        self.assertEqual(report["fixed"]["worst_ratio_and_ci"], [0.5, 0.5, 0.5])
        self.assertEqual(report["current"]["worst_ratio_by_model"], {"a": 0.25, "b": 1.0})
        self.assertEqual(report["top4"]["deployment"], {"tie": 48})
        with self.assertRaisesRegex(ValueError, "route"):
            r.summary(rows[:-1])

        rows[0]["failed_at"] = 2
        report = r.summary(rows)
        self.assertEqual(report["coverage"]["pairs_by_model"], {"a": 23, "b": 24})
        self.assertEqual(report["coverage"]["all_models"], 23)
        self.assertEqual(report["fixed"]["worst_ratio_and_ci"][0], round(0.5 ** (23 / 24), 4))
        self.assertEqual(report["fixed"]["all_models_ratio_and_ci"], [0.5] * 3)
        self.assertEqual(report["counts/untried"]["paths"], 47)
        self.assertEqual(report["counts/untried"]["recommendations_by_step"], [{"followed": 47}] * 4)
        self.assertEqual(report["counts/current"]["recommendations_by_step"], [])
        omitted = report["fixed"]["omitting_model"]
        self.assertEqual(omitted["a"], {"switches": 24, "worst_ratio_and_ci": [1.0] * 3})
        self.assertEqual(omitted["b"], {"switches": 23, "worst_ratio_and_ci": [0.25] * 3})
        for row in rows:
            if row["profile"] == "a" and row["arm"] == "current":
                row["failed_at"] = 1
        report = r.summary(rows)
        self.assertIsNone(report["fixed"]["all_models_ratio_and_ci"])
        self.assertIsNone(report["fixed"]["worst_ratio_by_model"]["a"])
        self.assertEqual(report["top4"]["deployment"], {"tie": 24})

    def test_interval_resamples_switches_within_service(self):
        self.assertEqual(paired.interval([[2, 2], [-1, -1]]), (2, 2))
        self.assertEqual(paired.interval([[0, 1], [0, -1]]), (-2, 2))
        # The extremes of four independent draws each have probability 1/256.
        self.assertEqual(paired.interval([[0, 1, 1, 2]]), (1, 7))

    def test_both_repeats_stay_in_the_same_cluster(self):
        arms = (*online.ARMS, "start", "rule_current", "rule_median", "rule_near")
        row = {
            "failed_at": None,
            "feasible": 1,
            "best_feasible": 1,
            "vs_best": "tie",
            "deploy": 0,
            **{f"vs_{arm}": "tie" for arm in arms},
        }
        pairs = {
            (s, t, b): {a: row.copy() for a in arms}
            for s in paired.SERVICES
            for t in online.TEST
            for b in (1, 2)
        }
        for (_, _, batch), group in pairs.items():
            group["median" if batch == 1 else "repeat"].update(vs_best="loss", deploy=1)
        summary = paired.summarize(pairs)
        self.assertEqual(summary["median"]["interval_pp"], [0, 0])
        self.assertEqual(summary["median"]["introduced"], 18)
        self.assertEqual(summary["median"]["corrected"], 18)
        self.assertEqual(summary["current"]["interval_pp"], [-50, -50])
        self.assertNotIn("errors", summary["rule_near"])
        with self.assertRaisesRegex(ValueError, "two complete"):
            paired.paired([], None)
