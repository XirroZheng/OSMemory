"""Check the measurement protocol, blinded four-step search and paired replay."""

import csv
import json
from dataclasses import replace
from io import StringIO
from itertools import combinations, product
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock, patch

from client import ModelError, Responses
from memory.trials import ArchivedTrial
from retrieval.tuning import Evidence, aggregate

from . import decision
from .dataset import load
from .decision import freeze, plans, trajectory
from .measure import FIELDS, check_settings, trial_result
from .protocol import (
    BLOCKS,
    DEFAULT_MODES,
    GRID,
    METRICS,
    MODES,
    PATTERNS,
    REF,
    TEST,
    TRAIN,
    TRANSITIONS,
    config_id,
    jobs,
    starting_configs,
    trial_digest,
    workloads,
)
from .scoring import baselines, compare, evaluate, random_search, report, search_usage
from .search import decode, next_prompt, plan

CAP = 240000
SEEDS = (11, 23, 37)
WINNERS = {w: i * 2 for i, w in enumerate(TRAIN)}
STARTS = {w: WINNERS[prior] for w, (prior, _, _) in TRANSITIONS.items()}
TRAFFIC = {w: (r, p) for stage in ("sources", "matrix") for w, r, p in workloads(stage, CAP)}


def row(task, i, b, stage="sources"):
    period, weight, quota = GRID[i]
    rate, pattern = TRAFFIC[task]
    return {
        "service": "redis",
        "trial": f"private-{stage}-{task}-{i}-{b}",
        "workload": task,
        "rate": rate,
        "burst": pattern,
        "config": i,
        "settings": {"cpu.max": f"{period * 1000 * quota // 100} {period * 1000}", "cpu.weight": str(weight)},
        "block": b,
        "p99": 1 + abs(i - WINNERS.get(task, 20)) + (10 if stage == "validation" else 0),
        "late": 0,
        "n": 1000,
        "progress": [4000] * 20,
        "foreground": {"nr_periods": 100, "nr_throttled": 50, "psi_usec": 1000000},
        "endpoints": ["2026-01-01T00:00:00+00:00", "2026-01-01T00:00:02+00:00"],
    }


def samples(stage, names):
    for w in names:
        configs = [STARTS[w]] if stage == "profile" else range(len(GRID))
        for b, i in product(BLOCKS[stage], configs):
            trial = trial_result(row(w, i, b, stage))
            yield ArchivedTrial(trial, trial.trial_id + "-before", trial.trial_id + "-after")


class MeasurementTests(TestCase):
    def test_design(self):
        self.assertEqual(PATTERNS, ("steady", "burst", "pulse"))
        self.assertEqual(TRAIN, tuple(f"R{i}" for i in range(1, 7)))
        self.assertEqual(TEST, tuple(f"R{i}" for i in range(21, 29)))
        self.assertEqual([TRAFFIC[w] for w in TRAIN], list(product([120000, 192000], range(3))))
        self.assertEqual(len(set(TRAFFIC.values())), len(TRAIN) + len(TEST))
        self.assertEqual(
            list(jobs("profile", CAP, 17, starts=STARTS)),
            [(0, w, CAP * pct // 100, pattern, STARTS[w]) for w, (_, pct, pattern) in TRANSITIONS.items()],
        )
        with self.assertRaises(ValueError):
            list(jobs("profile", CAP, 17))
        for stage, names, repeats in (("sources", TRAIN, 3), ("matrix", TEST, 5), ("validation", TEST, 5)):
            actual = list(jobs(stage, CAP, 11))
            expected = [
                (b, w, *TRAFFIC[w], i) for b, w, i in product(range(1, repeats + 1), names, range(36))
            ]
            self.assertCountEqual(actual, expected)
            self.assertNotEqual(actual, list(jobs(stage, CAP, 23)))

    def test_all_settings_round_trip_and_mismatches_fail(self):
        self.assertCountEqual(GRID, product((10, 50, 100), (50, 100, 200, 400), (50, 60, 70)))
        self.assertEqual(GRID[REF], (50, 100, 60))
        for i in range(36):
            raw = row("R1", i, 1)
            settings = raw["settings"]
            self.assertEqual(config_id(settings), i)
            ctx = {
                "records": [
                    {"target": {"locator": {"path": "/unit/foreground"}}, "parameter_id": key, "value": value}
                    for key, value in zip(FIELDS[:2], settings.values(), strict=True)
                ]
            }
            check_settings(ctx, settings)
            ctx["records"][0]["value"] = "max 100000"
            with self.assertRaises(ValueError):
                check_settings(ctx, settings)
        raw = row("R1", REF, 1)
        for cpu_max in ("max 50000", "30001 50000", "32500 50000", "0 0", "25000 50000"):
            with self.subTest(cpu_max=cpu_max), self.assertRaises(ValueError):
                trial_result({**raw, "settings": {**raw["settings"], "cpu.max": cpu_max}})
        trial = trial_result(row("R1", 0, 1))
        self.assertEqual([trial.metrics[k] for k in METRICS], [1, 100, 4000, 50, 50])
        for changes in ({"config": 2}, {"p99": 0}, {"n": 0}, {"late": 1001}, {"progress": []}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                trial_result({**raw, **changes})


def reply(label):
    return {"raw": label, "model": "version", "finish": "stop", "usage": {"prompt_tokens": 30}}


def allowed(msg):
    return msg.split("Allowed labels: ")[1].splitlines()[0].split()


def read_csv(file):
    with file.open() as f:
        return list(csv.DictReader(f))


class CollectionTests(TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.samples = {}
        for n, stage in enumerate(BLOCKS, 1):
            names = TRAIN if stage == "sources" else TEST
            (self.data / stage).mkdir()
            self.samples[stage] = list(samples(stage, names))
            self.update(
                stage,
                stage=stage,
                service="redis",
                version="test",
                seed=10000 * n,
                cap=CAP,
                warm=1,
                seconds=4,
                git="v",
                status="",
                boot="b",
                kernel="k",
                python="p",
                sha256={},
                trials=self.digests(stage),
            )
        reader = self.enterContext(patch("experiment.tuning.dataset.MemoryReader"))
        reader.side_effect = lambda root: Mock(trials=Mock(return_value=self.samples[root.parent.name]))

    def digests(self, stage):
        records = self.samples[stage]
        return {
            w: trial_digest(s for s in records if s.trial.workload == w)
            for w in sorted({s.trial.workload for s in records})
        }

    def update(self, folder, **changes):
        file = self.data / folder / "environment.json"
        manifest = json.loads(file.read_text()) if file.exists() else {}
        file.write_text(json.dumps(manifest | changes))

    def test_environment_and_digest_binding(self):
        for field, original in (("service", "redis"), ("boot", "b")):
            self.update("sources", **{field: "changed"})
            with self.assertRaisesRegex(ValueError, field):
                load(self.data)
            self.update("sources", **{field: original})
        for stage in BLOCKS:
            records = self.samples[stage]
            original = records[0]
            records[0] = replace(original, before="altered")
            with self.subTest(stage=stage), self.assertRaisesRegex(ValueError, f"changed {stage}"):
                load(self.data)
            records[0] = original

    def test_validation_cannot_reuse_primary_seed_or_snapshot(self):
        primary = json.loads((self.data / "matrix/environment.json").read_text())["seed"]
        for offset in (0, 1, 137, 2**32):
            self.update("validation", seed=primary + offset)
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, "independent"):
                load(self.data)
        records = self.samples["validation"]
        records[0] = replace(records[0], before=self.samples["matrix"][0].before)
        self.update("validation", seed=50000, trials=self.digests("validation"))
        with self.assertRaisesRegex(ValueError, "reuses"):
            load(self.data)

    def test_changed_traffic_and_wrong_deployment_rejected(self):
        with (
            patch("experiment.tuning.dataset.starting_configs", return_value={"R21": REF}),
            self.assertRaisesRegex(ValueError, "predecessor"),
        ):
            load(self.data)
        for record in self.samples["sources"]:
            if record.trial.workload == "R1":
                record.trial.features["rate"] = 168000
        self.update("sources", trials=self.digests("sources"))
        with self.assertRaisesRegex(ValueError, "mismatched sources"):
            load(self.data)

    def test_partial_validation_and_pinned_stages(self):
        archive = self.data / "archives.json"
        self.samples["validation"] = [s for s in self.samples["validation"] if s.trial.workload == "R22"]
        stages = [{"stage": s, "path": s, "blocks": BLOCKS[s], "trials": self.digests(s)} for s in BLOCKS]

        def replay(entries):
            archive.write_text(json.dumps({"service": "redis", "stages": entries}))
            return load(archive)

        _, _, _, targets, validation, _ = replay(stages)
        self.assertEqual(set(targets), set(TEST))
        self.assertEqual(set(validation), {"R22"})
        with self.assertRaisesRegex(ValueError, "duplicate"):
            replay([*stages, stages[0]])
        with self.assertRaisesRegex(ValueError, "three source"):
            replay([{**s, "blocks": [1]} if s["stage"] == "sources" else s for s in stages])

    def test_cli_and_offline_score(self):
        client = Mock(model="m", protocol="responses", endpoint_sha256="abc", reasoning_effort="low")
        client.complete_text.side_effect = lambda msg, **kw: reply("FINAL=" + allowed(msg)[0])
        args = [str(self.data), "--tasks", "R21"]
        logs = self.data / "study"
        # Check the collection once, then isolate CLI replay and output handling.
        with (
            patch.object(decision, "load", return_value=load(self.data)),
            patch.object(decision, "load_model", return_value=client) as profile,
            patch("sys.stdout", new=StringIO()),
            patch("sys.stderr", new=StringIO()),
        ):
            infer = [
                "decide",
                "infer",
                *args,
                "--expected-model",
                "version",
                "--profile",
                "lab",
                "--effort",
                "low",
            ]
            with patch("sys.argv", infer):
                decision.main()
                decision.main()
                profile.assert_called_with("lab", reasoning_effort="low")
                for field in ("model", "protocol", "endpoint_sha256", "reasoning_effort"):
                    with (
                        patch.object(client, field, "changed"),
                        self.assertRaisesRegex(ValueError, "transport changed"),
                    ):
                        decision.main()
            self.assertEqual(client.complete_text.call_count, 4 * len(SEEDS) * len(MODES))
            profile.reset_mock()
            score = ["decide", "score", *args]
            with patch("sys.argv", score):
                decision.main()
                with self.assertRaises(SystemExit):
                    decision.main()
            with patch("sys.argv", [*score, "--output", str(logs / "nested")]), self.assertRaises(SystemExit):
                decision.main()
            self.assertFalse((logs / "nested").exists())
            with patch("sys.argv", [*score, "--output", str(self.data / "check")]):
                decision.main()
            profile.assert_not_called()

        root = self.data / "study-scores"
        self.assertEqual((root / "grid.csv").read_bytes(), (self.data / "check/grid.csv").read_bytes())
        grid = read_csv(root / "grid.csv")
        steps = read_csv(root / "steps.csv")
        self.assertEqual(len(grid), 6 * 36 + 1 + 2 * 36)
        self.assertEqual(len(read_csv(root / "windows.csv")), 6 * 36 * 3 + 1 + 2 * 36 * 5)
        self.assertEqual(len(steps), (len(MODES) * len(SEEDS) + 2) * 5)
        self.assertTrue(all(int(r["config"]) == STARTS["R21"] for r in steps if r["step"] == "0"))
        for r in grid + steps:
            self.assertEqual(
                tuple(int(r[k]) for k in ("period_ms", "weight", "quota_pct")), GRID[int(r["config"])]
            )
        self.assertEqual({r["task"] for r in grid}, set(TRAIN) | {"R21"})
        menus = read_csv(root / "menus.csv")
        self.assertEqual(len(menus), len(SEEDS) * 36)
        self.assertEqual({int(r["seed"]) for r in menus}, set(SEEDS))
        history = read_csv(root / "history.csv")
        self.assertEqual(len(history), len(SEEDS) * (6 + 3 * 12 + 216))
        self.assertEqual({r["source"] for r in history}, set(TRAIN))
        self.assertEqual({r["mode"] for r in history}, set(MODES) - {"current"})
        self.assertNotIn("private-", str(grid + steps + history))

        for tolerance in (5, 10):
            primary, replica = [root / stage / f"within-{tolerance}pct" for stage in ("matrix", "validation")]
            a, b = read_csv(primary / "paths.csv"), read_csv(replica / "paths.csv")
            self.assertEqual(len(a), len(MODES) * len(SEEDS) + 3)
            self.assertEqual({r["mode"] for r in a}, {*MODES, "random", "nearest", "mean_rank"})
            self.assertEqual([r["choices"] for r in a], [r["choices"] for r in b])
            self.assertNotEqual(a[0]["limit_ms"], b[0]["limit_ms"])
            for folder in (primary, replica):
                pairs = read_csv(folder / "paired.csv")
                self.assertEqual([(r["method"], r["control"]) for r in pairs], list(combinations(MODES, 2)))
                self.assertEqual({int(r["paired"]) for r in pairs}, {len(SEEDS)})


class DecisionTests(TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory()))

        def tables(stage, tasks):
            return aggregate(samples(stage, tasks), config_key=config_id, blocks=BLOCKS[stage])

        self.sources = tables("sources", TRAIN)
        self.profiles = tables("profile", TEST)
        self.targets = tables("matrix", ["R21"])
        self.table = self.targets["R21"]
        self.item = self.arm("full")
        self.labels = [label for label, i in self.item["menu"].items() if i != STARTS["R21"]]
        self.request = {
            "expected_model": "version",
            "instructions": decision.INSTRUCTIONS,
            "timeout": 4,
            "stream": True,
            **decision.RETRY_POLICY,
        }

    def arm(self, mode):
        return plan("redis", "R21", 11, mode, self.sources, self.profiles["R21"])

    def test_parallel_design_and_shared_start(self):
        self.assertEqual(MODES, ("current", "winner", "top2", "delta", "state", "full"))
        self.assertEqual(DEFAULT_MODES, MODES)
        self.assertEqual(starting_configs(self.sources), STARTS)
        items = list(plans("redis", self.sources, self.profiles, TEST, MODES, SEEDS))
        self.assertCountEqual([(a["task"], a["mode"], a["seed"]) for a in items], product(TEST, MODES, SEEDS))
        layouts = {}
        for item in items:
            w, seed = item["task"], item["seed"]
            self.assertEqual(item["start"], STARTS[w])
            layout = item["menu"], item["initial"]
            self.assertEqual(layouts.setdefault((w, seed), layout), layout)
            self.assertNotRegex(item["prefix"], r"private-|R[0-9]")
            self.assertTrue(all(e["source"] in TRAIN for e in item["evidence"]))
        self.assertNotEqual(layouts["R21", 11][0], layouts["R21", 23][0])
        self.assertEqual(set(self.item["menu"]), {f"A{i:02}" for i in range(1, 37)})
        self.assertCountEqual(self.item["menu"].values(), range(36))
        for label, i in self.item["menu"].items():
            self.assertIn(f"{label}={'/'.join(map(str, GRID[i]))}", self.item["prefix"])

    def test_current_has_no_history_and_exports_an_empty_trace(self):
        arm = self.arm("current")
        self.assertEqual(arm["evidence"], [])
        self.assertNotIn("Source", arm["prefix"])
        self.assertIn("Initial measurement", arm["prefix"])
        self.assertEqual(arm, plan("redis", "R21", 11, "current", None, self.profiles["R21"]))
        path = {**arm, "choices": [arm["menu"][self.labels[0]]]}
        decision.export_evidence(
            "redis", self.data, self.sources, self.profiles, self.targets, {}, [arm], [path]
        )
        self.assertEqual(read_csv(self.data / "history.csv"), [])
        self.assertIn("source", (self.data / "history.csv").read_text())

    def test_history_budget_and_rank(self):
        winner, top2, full = (self.arm(m)["evidence"] for m in ("winner", "top2", "full"))
        self.assertEqual([e for e in top2 if e["winner"]], winner)
        self.assertEqual([e for e in full if e["winner"]], winner)
        for w in TRAIN:
            self.assertEqual([e["config"] for e in winner if e["source"] == w], [WINNERS[w]])
            order = sorted(self.sources[w], key=lambda i: (self.sources[w][i].metrics["p99_ms"], i))
            self.assertCountEqual([e["config"] for e in top2 if e["source"] == w], order[:2])
            self.assertCountEqual([e["config"] for e in full if e["source"] == w], range(36))
            rate, pattern = TRAFFIC[w]
            self.assertIn(f"Source {rate} {PATTERNS[pattern]} GET/s", self.item["prefix"])
        self.assertTrue(all(len(e["trials"]) == 3 for e in full))
        self.assertEqual(sum(line.startswith(("A", "*A")) for line in self.item["prefix"].splitlines()), 216)
        for name in ("nginx", "memcached"):
            arm = plan(name, "R21", 11, "full", self.sources, self.profiles["R21"])
            self.assertEqual(arm["prefix"], self.item["prefix"].replace("Redis", name.capitalize()))

    def test_delta_and_state_only_extend_the_same_top_two_rows(self):
        # Differences must use displayed precision, even if rounding the raw difference would differ.
        self.sources["R1"][0].metrics.update(p99_ms=1.00004, throttled_pct=12.5)
        self.sources["R1"][1].metrics.update(
            p99_ms=2.00006, ontime_pct=99.125, batch_p05=3600, pressure_pct=9.5
        )
        top2, delta, state = (self.arm(mode) for mode in ("top2", "delta", "state"))
        self.assertEqual(top2["evidence"], delta["evidence"])
        self.assertEqual(top2["evidence"], state["evidence"])

        def rows(arm):
            return [line for line in arm["prefix"].splitlines() if line.startswith(("A", "*A"))]

        for e, base, change, cpu in zip(top2["evidence"], rows(top2), rows(delta), rows(state), strict=True):
            special = e["source"] == "R1"
            difference = " +1.0001 -0.875 -400" if special else " +1.0000 +0.000 +0"
            self.assertEqual(change, base if e["winner"] else base + difference)
            extra = " 50.0 50.0"
            if special:
                extra = " 12.5 50.0" if e["winner"] else " 50.0 9.5"
            self.assertEqual(cpu, base + extra)

    def test_feasibility_and_baselines(self):
        orders = baselines(self.sources, {"rate": 175000, "burst": 2}, start=STARTS["R21"])
        self.assertEqual(set(orders), {"nearest", "mean_rank"})
        self.assertEqual(orders["nearest"][0], WINNERS["R6"])
        for order in orders.values():
            self.assertCountEqual(order, set(range(36)) - {STARTS["R21"]})
        self.sources["R5"][WINNERS["R5"]].metrics["batch_p05"] = 3499
        self.assertEqual(starting_configs(self.sources)["R21"], WINNERS["R5"] - 1)
        for value in self.sources["R5"].values():
            value.metrics["ontime_pct"] = 98
        with self.assertRaisesRegex(ValueError, "no feasible predecessor"):
            starting_configs(self.sources)

    def test_four_steps_only_reveal_prior_choices(self):
        menu = self.item["menu"]
        chosen = self.labels[:4]
        for i, evidence in self.table.items():
            evidence.metrics["p99_ms"] = 97000 + i
        client = Mock()
        client.complete_text.side_effect = [reply(label) for label in chosen]
        args = (self.data / "four", self.item, self.table, 4, self.request)
        result = trajectory(*args, client)
        self.assertEqual(result["choices"], [menu[label] for label in chosen])
        self.assertEqual(result["through_step"], [30, 60, 90, 120])
        self.assertEqual(result, trajectory(*args))
        for n, call in enumerate(client.complete_text.call_args_list):
            msg = call.args[0]
            self.assertEqual(allowed(msg), self.labels[n:])
            for label, i in menu.items():
                self.assertEqual(f"{97000 + i}.0000" in msg, label in chosen[:n])
        self.assertNotIn("97000.", next_prompt(self.item, {}, 4))

    def test_strict_choice_and_single_retry(self):
        first, second = self.labels[:2]
        start = next(label for label in self.item["menu"] if label not in self.labels)
        feedback = {first: self.table[self.item["menu"][first]].metrics}
        for raw in (second, f"FINAL={second}", f"extra line\nFINAL={second}\n"):
            self.assertEqual(decode(self.item, feedback, reply(raw), "version"), (second, None))
        for raw in (
            "A",
            "A1",
            "A00",
            "A37",
            "AA1",
            "A001",
            "a01",
            "A01\nA02",
            "FINAL=A01 or A02",
            "FINAL=A01\nFINAL=A02",
            "I prefer A01",
        ):
            self.assertEqual(decode(self.item, feedback, reply(raw), "version"), (None, "invalid_choice"))
        for label in (first, start):
            self.assertEqual(decode(self.item, feedback, reply(label), "version"), (None, "repeat"))
        for field, value, code in (
            ("finish", "length", "invalid_choice"),
            ("model", "other", "unverified_model"),
        ):
            response = {**reply(second), field: value}
            self.assertEqual(decode(self.item, feedback, response, "version"), (None, code))
        client = Mock()
        client.complete_text.side_effect = [reply("no choice"), reply(f"FINAL={first}")]
        result = trajectory(self.data / "retry", self.item, self.table, 1, self.request, client)
        self.assertEqual(result["through_step"], [60])
        self.assertEqual(result["initial_tokens"], 30)
        self.assertEqual(result["first_try_steps"], 0)
        self.assertEqual(client.complete_text.call_args_list[0], client.complete_text.call_args_list[1])

    def test_concurrent_arms_send_only_their_own_prompt(self):
        arms = list(plans("redis", self.sources, self.profiles, ["R21"], ["current", "winner"], [11]))
        menu = arms[0]["menu"]
        labels = [label for label, i in menu.items() if i != STARTS["R21"]]
        expected = {}
        for arm, first in zip(arms, labels[:2], strict=True):
            feedback = {first: self.targets["R21"][menu[first]].metrics}
            expected[next_prompt(arm, {}, 2)] = first
            expected[next_prompt(arm, feedback, 2)] = labels[2]
        # Both arms must issue their requests concurrently through the same adapter.
        barrier = Barrier(2, timeout=5)

        def respond(request, **kwargs):
            barrier.wait()
            self.assertFalse(request["store"])
            self.assertTrue(request["stream"])
            self.assertEqual(request["instructions"], decision.INSTRUCTIONS)
            self.assertFalse({"previous_response_id", "conversation", "tools"} & request.keys())
            [message] = request["input"]
            self.assertEqual(set(message), {"role", "content"})
            self.assertEqual(message["role"], "user")
            text = expected[message["content"]]
            return {
                "model": "version",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    }
                ],
            }

        client = Responses(url="https://fixture.invalid/v1/responses", model="m", api_key="fixture")
        with (
            patch("client.transport.Transport.post", side_effect=respond),
            patch("sys.stdout", new=StringIO()),
        ):
            paths = decision.run(self.data, arms, self.targets, 2, self.request, client=client, workers=2)
        for path, first in zip(paths, labels[:2], strict=True):
            self.assertEqual(path["choices"], [menu[first], menu[labels[2]]])

    def test_frozen_round(self):
        folder = self.data / "experiment"
        freeze(folder, "dataset", [self.item], 4, self.request)
        self.assertEqual(freeze(folder, "dataset", [self.item], 4, None), self.request)
        for key, value in (("dataset", "new"), ("budget", 3), ("request", {}), ("items", [])):
            args = {"dataset": "dataset", "budget": 4, "request": self.request, "items": [self.item]}
            with self.assertRaises(ValueError):
                freeze(folder, **{**args, key: value})

    def test_score_rejects_other_retry_policies(self):
        folder = self.data / "experiment"
        freeze(folder, "dataset", [self.item], 4, self.request)
        path = folder / "plan.json"
        saved = json.loads(path.read_text())
        saved["transport"]["max_retries"] = 0
        path.write_text(json.dumps(saved))
        with self.assertRaisesRegex(ValueError, "changed"):
            freeze(folder, "dataset", [self.item], 4, None)

    def test_failed_call_retries_the_same_prompt_and_replays_without_new_requests(self):
        label = next(k for k, i in self.item["menu"].items() if i != STARTS["R21"])
        for error in (
            ModelError("http_error", 503),
            ModelError("invalid_response"),
            ModelError("incomplete_stream"),
        ):
            with self.subTest(error=error):
                args = (self.data / str(error), self.item, self.targets["R21"], 1, self.request)
                client = Mock()
                client.complete_text.side_effect = [error, reply(label)]
                result = trajectory(*args, client)
                self.assertEqual(result["attempts"], 2)
                self.assertEqual(result["errors"], [str(error)])
                self.assertEqual(result["choices"], [self.item["menu"][label]])
                self.assertEqual(result["first_try_steps"], 0)
                self.assertEqual(
                    client.complete_text.call_args_list[0], client.complete_text.call_args_list[1]
                )
                self.assertEqual(trajectory(*args), result)
                self.assertEqual(trajectory(*args, client), result)
                self.assertEqual(client.complete_text.call_count, 2)

    def test_wrong_model_never_counts_as_a_choice(self):
        client = Mock()
        client.complete_text.return_value = dict(reply(self.labels[0]), model="different")
        result = trajectory(self.data / "changed", self.item, self.targets["R21"], 4, self.request, client)
        self.assertEqual(client.complete_text.call_count, 2)
        self.assertEqual(result["errors"], ["unverified_model", "unverified_model"])
        self.assertEqual(result["error"], "unverified_model")
        self.assertEqual(result["choices"], [])

    def test_resumption_and_bounded_retries(self):
        file = self.data / "answers.jsonl"
        labels = [k for k, i in self.item["menu"].items() if i != STARTS["R21"]]
        client = Mock()
        args = (file, self.item, self.targets["R21"], 3, self.request)
        client.complete_text.side_effect = [reply(labels[0]), ModelError("timeout"), KeyboardInterrupt]
        with self.assertRaises(KeyboardInterrupt):
            trajectory(*args, client)
        with self.assertRaisesRegex(ValueError, "incomplete log"):
            trajectory(*args)
        client.complete_text.side_effect = [reply(labels[1]), reply(labels[1]), reply(labels[1])]
        result = trajectory(*args, client)
        self.assertEqual(result, trajectory(*args))
        self.assertEqual(result["attempts"], 5)
        self.assertEqual(result["errors"], ["timeout", "repeat", "repeat"])
        self.assertEqual(len(result["choices"]), 2)
        self.assertEqual(result["tokens"], 120)
        self.assertEqual(result["through_step"], [30, None])
        self.targets["R21"][result["choices"][0]].metrics["p99_ms"] += 100
        with self.assertRaisesRegex(ValueError, "unexpected"):
            trajectory(*args)


class ScoringTests(TestCase):
    def setUp(self):
        self.start = 5
        self.table = {
            i: Evidence({"p99_ms": ms, "ontime_pct": 99, "batch_p05": 3500}, ())
            for i, ms in enumerate([100, 105, 1, 115, 120, 130])
        }
        self.table[2].metrics["batch_p05"] = 3499

    def test_hit_miss_and_censoring(self):
        for choices, first, cost in (([2, 1], 2, 2), ([2, 3, 4], None, 4), ([2, 4], None, None)):
            row = evaluate(self.table, choices, 3, 0.05, start=self.start)
            self.assertEqual((row["first"], row["cost"], row["violations"]), (first, cost, 1))
        self.assertIsNone(evaluate(self.table, [2], 3, 0.05, start=self.start)["hit2"])
        self.assertEqual(evaluate(self.table, [1], 3, 0.05, start=self.start)["hit3"], 1)
        for choices in ([3, 3], [self.start], [0, 1, 2, 3]):
            with self.assertRaises(ValueError):
                evaluate(self.table, choices, 3, 0.05, start=self.start)
        for x in self.table.values():
            x.metrics["ontime_pct"] = 98
        with self.assertRaisesRegex(ValueError, "no feasible"):
            evaluate(self.table, [], 3, 0.05, start=self.start)

    def test_stop_trials_exclude_later_choices_and_miss_penalty(self):
        for choices, expected in (([0, 2, 3], 1), ([2, 3, 4], 3), ([2], None), ([2, 0], 2)):
            with self.subTest(choices=choices):
                self.assertEqual(
                    evaluate(self.table, choices, 3, 0.05, start=self.start)["stop_trials"], expected
                )
        self.table[self.start].metrics["p99_ms"] = 100
        self.assertEqual(evaluate(self.table, [0], 3, 0.05, start=self.start)["stop_trials"], 0)

    def test_token_accounting_stops_at_hit_or_exhaustion(self):
        path = {"first_try_steps": 1, "through_step": [50, 170, 260]}
        for choices, stop, first in (
            ([0, 2, 3], 50, 1),
            ([2, 1, 3], 170, None),
            ([2, 3, 4], 260, None),
            ([2, 3], None, None),
        ):
            result = evaluate(self.table, choices, 3, 0.05, start=self.start)
            self.assertEqual(search_usage(path, result, 3), {"first_try_cost": first, "stop_tokens": stop})

    def test_random_curve_and_reference(self):
        result = random_search(self.table, 2, 0.05, start=self.start)
        self.assertAlmostEqual(result["hit1"], 0.4)
        self.assertAlmostEqual(result["hit2"], 0.7)
        self.assertAlmostEqual(result["cost"], 1.9)
        self.assertAlmostEqual(result["stop_trials"], 1.6)
        self.table[self.start].metrics["p99_ms"] = 100
        self.assertEqual(random_search(self.table, 2, 0.05, start=self.start)["cost"], 0)
        self.assertEqual(evaluate(self.table, [], 2, 0.05, start=self.start)["first"], 0)

    def test_early_failures_contribute_to_observed_rounds_and_bounds(self):
        rows = [
            {"task": "t", "seed": 1, "mode": "current", "start": self.start, "choices": [2]},
            {"task": "t", "seed": 2, "mode": "current", "start": self.start, "choices": [0, 1, 2]},
        ]
        with TemporaryDirectory() as tmp:
            summary = report("redis", Path(tmp), {"t": self.table}, rows, 3, 0.05, ["current"])[0]
        self.assertEqual(summary["stop_trials"], 1)
        self.assertEqual(summary["hit1"], 0.5)
        self.assertEqual(summary["hit1_n"], 2)
        self.assertEqual(summary["hit2_n"], 1)
        self.assertEqual((summary["hit2_low"], summary["hit2_high"]), (0.5, 1.0))
        self.assertEqual((summary["cost_low"], summary["cost_high"]), (1.5, 2.5))

    def test_unknown_pair_is_bounded_not_imputed(self):
        rows = [
            {"task": "T", "seed": 1, "mode": "top2", "tested": 2, "cost": None, "hit4": None},
            {"task": "T", "seed": 1, "mode": "winner", "tested": 4, "cost": 3, "hit4": 1},
        ]
        result = compare(rows, "top2", "winner", 4)
        self.assertIsNone(result["cost_delta"])
        self.assertEqual((result["delta_low"], result["delta_high"]), (0, 2))

    def test_match_seeds_then_average_tasks(self):
        rows = []
        for task, seed, a, b in (("x", 1, 1, 2), ("x", 2, 1, 2), ("y", 1, 5, 2), ("y", 2, None, 1)):
            for mode, cost in (("top2", a), ("winner", b)):
                rows.append(
                    {
                        "task": task,
                        "seed": seed,
                        "mode": mode,
                        "cost": cost,
                        "tested": 4 if cost else 1,
                        "hit4": cost != 5 if cost is not None else None,
                        "stop_trials": min(cost, 4) if cost is not None else None,
                    }
                )
        result = compare(rows, "top2", "winner", 4)
        self.assertEqual(result["hit2_pairs"], 3)
        self.assertEqual(result["hit2_delta"], -0.5)
        self.assertEqual((result["hit2_low"], result["hit2_high"]), (-0.5, -0.25))
        self.assertEqual(result["paired"], 3)
        self.assertEqual(result["cost_delta"], 1)
        self.assertEqual(result["stop_trials_delta"], 0.5)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            compare([*rows, rows[0]], "top2", "winner", 4)
        with self.assertRaisesRegex(ValueError, "unmatched"):
            compare(rows[:-1], "top2", "winner", 4)
