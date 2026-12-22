"""Checks for transfer, sequential feedback and censored time to target."""

import csv
import json
from dataclasses import replace
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock, patch

from client import ModelError, Responses
from memory.trials import ArchivedTrial
from retrieval.tuning import Evidence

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
    REF,
    TEST,
    TRAIN,
    jobs,
    trial_digest,
)
from .scoring import (
    baselines,
    candidate_stats,
    compare,
    evaluate,
    random_search,
    report,
    search_usage,
)
from .search import decode, next_prompt, plan


STARTS = dict(zip(TEST, (0, 2, 4, 6), strict=True))


def row(task, i, b):
    period, weight = GRID[i]
    index = (TRAIN + TEST).index(task)
    return {
        "service": "redis",
        "trial": f"private-{task}-{i}-{b}",
        "workload": task,
        "rate": (120000, 120000, 192000, 192000, 163200, 163200, 177600, 177600)[index],
        "burst": index % 2 if task in TRAIN else 1 - index % 2,
        "config": i,
        "settings": {"cpu.max": f"{600 * period} {1000 * period}", "cpu.weight": str(weight)},
        "block": b,
        "p99": 1 + abs(i - index * 2),
        "late": 0,
        "n": 1000,
        "progress": [4000] * 20,
        "foreground": {"nr_periods": 100, "nr_throttled": 50, "psi_usec": 1000000},
        "endpoints": ["2026-01-01T00:00:00+00:00", "2026-01-01T00:00:02+00:00"],
    }


def sample(w, i, block):
    return ArchivedTrial(trial_result(row(w, i, block)), "pre", "post")


class MeasurementTests(TestCase):
    def test_design(self):
        matrix = list(jobs("matrix", 240000, 11))
        self.assertEqual(len(set(matrix)), 240)
        self.assertEqual(sorted(matrix), sorted(jobs("matrix", 240000, 13)))
        self.assertNotEqual(matrix, list(jobs("matrix", 240000, 13)))
        with self.assertRaises(ValueError):
            list(jobs("profile", 240000, 17))
        profile = list(jobs("profile", 240000, 17, starts=STARTS))
        self.assertEqual(
            profile,
            [
                (0, "R17", 163200, 1, 0),
                (0, "R18", 163200, 0, 2),
                (0, "R19", 177600, 1, 4),
                (0, "R20", 177600, 0, 6),
            ],
        )
        self.assertEqual(sorted(matrix), sorted(jobs("validation", 240000, 17)))
        self.assertEqual({r[1] for r in jobs("sources", 240000, 12)}, set(TRAIN))
        self.assertFalse(set(TRAIN) & set(TEST))
        self.assertEqual(GRID[REF], (50, 100))
        trial = trial_result(row("R1", 0, 1))
        self.assertEqual([trial.metrics[k] for k in METRICS], [1, 100, 4000, 50, 50])

    def test_readback_and_invalid_measurements(self):
        raw = row("R1", REF, 1)
        ctx = {
            "records": [
                {"target": {"locator": {"path": "/unit/foreground"}}, "parameter_id": key, "value": value}
                for key, value in zip(FIELDS[:2], raw["settings"].values(), strict=True)
            ]
        }
        check_settings(ctx, raw["settings"])
        ctx["records"][0]["value"] = "max 100000"
        with self.assertRaises(ValueError):
            check_settings(ctx, raw["settings"])
        for changes in ({"config": 2}, {"p99": 0}, {"n": 0}, {"late": 1001}, {"progress": []}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                trial_result({**raw, **changes})


def reply(letter):
    return {"raw": letter, "model": "version", "finish": "stop", "usage": {"prompt_tokens": 30}}


class BlindTest(TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.samples = {}
        for stage, names in (("profile", TEST), ("matrix", TEST), ("validation", TEST), ("sources", TRAIN)):
            folder = self.data / stage
            folder.mkdir()
            self.samples[stage] = []
            manifest = {
                "stage": stage,
                "service": "redis",
                "version": "test",
                "seed": 10000 * (1 + list(BLOCKS).index(stage)),
                "cap": 240000,
                "warm": 1,
                "seconds": 4,
                "git": "v",
                "status": "",
                "boot": "b",
                "kernel": "k",
                "python": "p",
                "sha256": {},
                "trials": {},
            }
            for w in names:
                records = (
                    [sample(w, STARTS[w], 0)]
                    if stage == "profile"
                    else [sample(w, i, b) for b in BLOCKS[stage] for i in range(len(GRID))]
                )
                if stage == "validation":
                    for record in records:
                        record.trial.metrics["p99_ms"] += 10
                records = [
                    replace(
                        r,
                        before=f"{stage}-{r.trial.trial_id}-before",
                        after=f"{stage}-{r.trial.trial_id}-after",
                        trial=replace(r.trial, trial_id=f"{stage}-{r.trial.trial_id}"),
                    )
                    for r in records
                ]
                self.samples[stage].extend(records)
                manifest["trials"][w] = trial_digest(records)
            (folder / "environment.json").write_text(json.dumps(manifest))
        reader = self.enterContext(patch("experiment.tuning.dataset.MemoryReader"))
        reader.side_effect = lambda root: Mock(trials=Mock(return_value=self.samples[root.parent.name]))
        self.service, self.sources, self.profiles, self.targets, self.validation, self.dataset = load(
            self.data
        )
        self.item = plan(self.service, "R17", 11, "full", self.sources, self.profiles["R17"])
        self.request = {
            "expected_model": "version",
            "instructions": decision.INSTRUCTIONS,
            "timeout": 4,
            "stream": True,
            **decision.RETRY_POLICY,
        }

    def test_cross_service_data_is_rejected(self):
        file = self.data / "sources" / "environment.json"
        file.write_text(json.dumps({**json.loads(file.read_text()), "service": "nginx"}))
        with self.assertRaisesRegex(ValueError, "disagree on service"):
            load(self.data)

    def test_each_service_uses_the_same_prompt_template(self):
        profile = self.profiles["R17"]
        for name in ("nginx", "memcached", "redis"):
            for sample in profile[STARTS["R17"]].samples:
                sample.trial.features["service"] = name
            arm = plan(name, "R17", 11, "full", self.sources, profile)
            self.assertEqual(arm["prefix"], self.item["prefix"].replace("Redis", name.capitalize()))

    def test_one_reused_snapshot_rejected_even_with_recomputed_digest(self):
        records = self.samples["validation"]
        records[0] = replace(records[0], before=self.samples["matrix"][0].before)
        file = self.data / "validation" / "environment.json"
        manifest = json.loads(file.read_text())
        manifest["trials"]["R17"] = trial_digest([r for r in records if r.trial.workload == "R17"])
        file.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "reuses"):
            load(self.data)

    def test_archive_source_count_matches_prompt(self):
        archive = self.data / "archives.json"
        entry = {"stage": "sources", "blocks": [1], "path": "sources", "trials": {"R1": "x"}}
        archive.write_text(json.dumps({"service": "redis", "stages": [entry]}))
        with self.assertRaisesRegex(ValueError, "three source"):
            load(archive)

    def test_target_grid_is_sealed(self):
        args = (self.service, self.sources, self.profiles, TEST, MODES, [11, 23])
        initial = list(plans(*args))
        self.targets["R17"][1].metrics["p99_ms"] = 123456789
        self.validation["R17"][1].metrics["p99_ms"] = 123456789
        self.assertEqual(initial, list(plans(*args)))
        self.assertEqual(len(initial), len(TEST) * len(MODES) * 2)
        for arm in initial:
            self.assertNotRegex(arm["prefix"], r"private-|R[0-9]|123456789")
            self.assertFalse(any(e["source"] in TEST for e in arm["evidence"]))

    def test_history_budget_and_matching(self):
        arms = {i["mode"]: i for i in plans(self.service, self.sources, self.profiles, ["R17"], MODES, [11])}
        sizes = {m: len(arm["evidence"]) for m, arm in arms.items()}
        self.assertEqual(
            sizes,
            {"absolute": 8, "relative": 8, "masked": 8, "placebo": 8, "winner": 4, "top2": 8, "full": 48},
        )
        full = arms["full"]
        for arm in arms.values():
            self.assertEqual(arm["menu"], full["menu"])
            self.assertEqual(arm["initial"], full["initial"])
            self.assertEqual([e for e in arm["evidence"] if e["winner"]], arms["winner"]["evidence"])
            self.assertTrue(all({**e, "hidden": False} in full["evidence"] for e in arm["evidence"]))
        champs = {e["config"] for e in arms["winner"]["evidence"]}
        other = {e["config"] for e in arms["absolute"]["evidence"] if not e["winner"]}
        self.assertEqual(len(other), 1)
        self.assertFalse(champs & other)
        for w in TRAIN:
            configs = {e["config"] for e in arms["top2"]["evidence"] if e["source"] == w}
            order = sorted(self.sources[w], key=lambda i: (self.sources[w][i].metrics["p99_ms"], i))
            self.assertEqual(configs, set(order[:2]))

    def test_control_changes_only_extra_identity_across_layouts(self):
        for task in TEST:
            extras = set()
            for seed in (11, 23):
                masked, placebo = (
                    plan(self.service, task, seed, m, self.sources, self.profiles[task])
                    for m in ("masked", "placebo")
                )
                self.assertEqual(masked["start"], STARTS[task])
                self.assertEqual(masked["menu"], placebo["menu"])
                self.assertEqual(masked["initial"], placebo["initial"])
                pair = []
                for arm in (masked, placebo):
                    (key,) = {r["config"] for r in arm["evidence"] if r["hidden"]}
                    self.assertNotIn(key, STARTS.values())
                    pair.append(key)
                self.assertNotEqual(*pair)
                extras.add(tuple(pair))
                diff = [
                    (a, b)
                    for a, b in zip(
                        masked["prefix"].splitlines(), placebo["prefix"].splitlines(), strict=True
                    )
                    if a != b
                ]
                self.assertEqual(len(diff), len(TRAIN))
                for a, b in diff:
                    self.assertEqual(a[1:], " ? ? ?")
                    self.assertEqual(b[1:], " ? ? ?")
            self.assertEqual(len(extras), 1)

    def test_collection_rejects_wrong_deployed_setting(self):
        with patch("experiment.tuning.dataset.starting_configs", return_value={"R17": REF}):
            with self.assertRaisesRegex(ValueError, "predecessor"):
                load(self.data)

    def test_mask_changes_only_the_extra_values(self):
        for task in TEST:
            for seed in (11, 23, 37):
                pair = [
                    plan(self.service, task, seed, m, self.sources, self.profiles[task])
                    for m in ("absolute", "masked")
                ]
                shown, hidden = pair
                self.assertEqual(shown["menu"], hidden["menu"])
                self.assertEqual(shown["initial"], hidden["initial"])
                for a, b in zip(shown["evidence"], hidden["evidence"], strict=True):
                    self.assertFalse(a["hidden"])
                    self.assertEqual({**a, "hidden": not a["winner"]}, b)
                count = 0
                for a, b in zip(
                    next_prompt(shown, {}, 4).splitlines(),
                    next_prompt(hidden, {}, 4).splitlines(),
                    strict=True,
                ):
                    if a == b:
                        continue
                    count += 1
                    label = a.split()[0]
                    self.assertIn(label, shown["menu"])
                    self.assertEqual(b, label + " ? ? ?")
                self.assertEqual(count, 4)

    def test_relative_changes_only_nonwinner_latency(self):
        arms = {
            i["mode"]: i
            for i in plans(self.service, self.sources, self.profiles, ["R17"], ("absolute", "relative"), [11])
        }
        a, r = arms["absolute"], arms["relative"]
        self.assertEqual(a["evidence"], r["evidence"])
        self.assertEqual(a["menu"], r["menu"])
        # An extra row can appear before its own winner. Resolve references by source.
        winners = {e["source"]: e["config"] for e in a["evidence"] if e["winner"]}
        expected = []
        for e in a["evidence"]:
            if not e["winner"]:
                table = self.sources[e["source"]]
                win = table[winners[e["source"]]].metrics["p99_ms"]
                extra = table[e["config"]].metrics["p99_ms"]
                expected.append(f"{100 * (extra / win - 1):+.2f}%")
        feedback = {"A": {"p99_ms": 121.25, "ontime_pct": 100, "batch_p05": 4000}}
        original = next_prompt(a, feedback, 4).splitlines()
        relative = next_prompt(r, feedback, 4).splitlines()
        changed = []
        for x, y in zip(original, relative, strict=True):
            if x != y:
                label, _, other = x.split(" ", 2)
                gap = y.split()[1]
                self.assertEqual(y, f"{label} {gap} {other}")
                changed.append(gap)
        self.assertEqual(changed, expected)
        self.assertIn("A 121.25 100.000 4000", relative)

    def test_replay_with_partial_validation_and_pinned_stages(self):
        archive = self.data / "archives.json"
        stages = []
        for stage, samples in self.samples.items():
            if stage == "validation":
                samples[:] = [r for r in samples if r.trial.workload == "R18"]
            for sample in samples:
                sample.trial.features.pop("service")
                sample.trial.features["internal_note"] = "private"
            trials = {
                w: trial_digest(s for s in samples if s.trial.workload == w)
                for w in sorted({s.trial.workload for s in samples})
            }
            stages.append({"stage": stage, "path": stage, "blocks": BLOCKS[stage], "trials": trials})
        archive.write_text(json.dumps({"service": "redis", "stages": stages}))
        args = [str(archive), "--seeds", "11", "--budget", "1"]
        client = Mock(model="m", protocol="responses", endpoint_sha256="abc", reasoning_effort=None)
        client.complete_text.side_effect = lambda msg, **kw: reply(msg.split("Allowed letters: ")[1][0])
        with (
            patch.object(decision, "load_model", return_value=client),
            patch("sys.stdout", new=StringIO()),
        ):
            with patch("sys.argv", ["decide", "infer", *args, "--expected-model", "version"]):
                decision.main()
            with patch("sys.argv", ["decide", "score", *args]):
                decision.main()
        self.assertEqual(client.complete_text.call_count, len(TEST) * len(DEFAULT_MODES))
        self.assertNotIn("internal_note", (self.data / "study-scores" / "grid.csv").read_text())
        for stage, expected in (("matrix", set(TEST)), ("validation", {"R18"})):
            root = self.data / "study-scores" / stage / "within-5pct"
            with (root / "paths.csv").open() as f:
                self.assertEqual({r["task"] for r in csv.DictReader(f)}, expected)
            # Only the second task has validation. Its arms ran in rotated order.
            with (root / "paired.csv").open() as f:
                first = next(csv.DictReader(f))
            self.assertEqual((first["method"], first["control"]), ("masked", "winner"))
        stages.append(stages[0])
        archive.write_text(json.dumps({"service": "redis", "stages": stages}))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            load(archive)
        stages.pop()
        stages[0]["trials"]["R17"] = "changed"
        archive.write_text(json.dumps({"service": "redis", "stages": stages}))
        with self.assertRaisesRegex(ValueError, "changed profile"):
            load(archive)

    def test_unique_declared_answer_and_single_format_retry(self):
        label = next(k for k, i in self.item["menu"].items() if i != STARTS["R17"])
        for raw in (label, f"FINAL={label}", f"extra line\nFINAL={label}\n"):
            self.assertEqual(decode(self.item, {}, reply(raw), "version"), (label, None))
        for raw in ("FINAL=A\nFINAL=B", "FINAL=A or B", "A\nB", "FINAL=Z", "I prefer A"):
            self.assertEqual(decode(self.item, {}, reply(raw), "version")[1], "invalid_choice")
        client = Mock()
        client.complete_text.side_effect = [reply("no choice"), reply(f"FINAL={label}")]
        result = trajectory(self.data / "retry", self.item, self.targets["R17"], 1, self.request, client)
        self.assertEqual(result["through_step"], [60])
        self.assertEqual(result["initial_tokens"], 30)
        self.assertEqual(result["first_try_steps"], 0)
        self.assertEqual(client.complete_text.call_args_list[0], client.complete_text.call_args_list[1])

    def test_manifest_and_changed_history(self):
        original = self.samples["sources"][0]
        self.samples["sources"][0] = replace(original, before="new")
        with self.assertRaisesRegex(ValueError, "changed sources"):
            load(self.data)
        self.samples["sources"][0] = original
        self.samples["matrix"][0] = replace(self.samples["matrix"][0], before="new")
        with self.assertRaisesRegex(ValueError, "changed matrix"):
            load(self.data)
        file = self.data / "profile" / "environment.json"
        file.write_text(json.dumps({**json.loads(file.read_text()), "boot": "different"}))
        with self.assertRaisesRegex(ValueError, "boot"):
            load(self.data)

    def test_validation_cannot_reuse_primary_seed_or_replace_measurements(self):
        manifest = self.data / "validation" / "environment.json"
        saved = manifest.read_text()
        primary = json.loads((self.data / "matrix" / "environment.json").read_text())["seed"]
        # Same root, overlapping shuffle seeds, overlapping request seeds and unsigned wrap.
        for offset in (0, 1, 137, 2**32):
            manifest.write_text(json.dumps({**json.loads(saved), "seed": primary + offset}))
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, "independent"):
                load(self.data)
        manifest.write_text(saved)
        self.samples["validation"][0] = replace(self.samples["validation"][0], before="altered")
        with self.assertRaisesRegex(ValueError, "changed validation"):
            load(self.data)

    def test_wrong_source_features_rejected(self):
        samples = self.samples["sources"]
        for record in samples:
            if record.trial.workload == "R1":
                record.trial.features["rate"] = 168000
        file = self.data / "sources" / "environment.json"
        manifest = json.loads(file.read_text())
        manifest["trials"]["R1"] = trial_digest([r for r in samples if r.trial.workload == "R1"])
        file.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "mismatched sources"):
            load(self.data)

    def test_finished_choice_cannot_leak_into_another_trajectory(self):
        table = self.targets["R17"]
        menu = self.item["menu"]
        first = next(k for k, i in menu.items() if i != STARTS["R17"])
        table[menu[first]].metrics["p99_ms"] = 12345.67
        path = self.data / "failed.jsonl"
        client = Mock()
        client.complete_text.side_effect = [reply(first), ModelError("timeout"), ModelError("timeout")]
        result = trajectory(path, self.item, table, 4, self.request, client)
        self.assertEqual(result["choices"], [menu[first]])
        self.assertEqual(result["errors"], ["timeout", "timeout"])
        self.assertEqual(client.complete_text.call_count, 3)
        self.assertIn("12345.67", client.complete_text.call_args.args[0])
        self.assertNotIn("12345.67", next_prompt(self.item, {}, 4))
        self.assertEqual(result, trajectory(path, self.item, table, 4, self.request, client))
        self.assertEqual(client.complete_text.call_count, 3)

    def test_concurrent_arms_send_only_their_own_prompt(self):
        arms = list(plans(self.service, self.sources, self.profiles, ["R17"], ["masked", "winner"], [11]))
        menu = arms[0]["menu"]
        labels = [label for label, i in menu.items() if i != STARTS["R17"]]
        expected = {}
        for arm, first in zip(arms, labels[:2], strict=True):
            feedback = {first: self.targets["R17"][menu[first]].metrics}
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
        freeze(folder, self.dataset, [self.item], 4, self.request)
        self.assertEqual(freeze(folder, self.dataset, [self.item], 4, None), self.request)
        for key, value in (("dataset", "new"), ("budget", 3), ("request", {}), ("items", [])):
            args = {"dataset": self.dataset, "budget": 4, "request": self.request, "items": [self.item]}
            with self.assertRaises(ValueError):
                freeze(folder, **{**args, key: value})

    def test_previous_round_can_be_scored_but_not_extended_with_new_instructions(self):
        folder = self.data / "previous"
        previous = self.request.copy()
        del previous["instructions"]
        freeze(folder, self.dataset, [self.item], 4, previous)
        self.assertEqual(freeze(folder, self.dataset, [self.item], 4, None), previous)
        with self.assertRaisesRegex(ValueError, "transport changed"):
            freeze(folder, self.dataset, [self.item], 4, self.request)

    def test_score_rejects_other_retry_policies(self):
        folder = self.data / "experiment"
        freeze(folder, self.dataset, [self.item], 4, self.request)
        path = folder / "plan.json"
        saved = json.loads(path.read_text())
        saved["transport"]["max_retries"] = 0
        path.write_text(json.dumps(saved))
        with self.assertRaisesRegex(ValueError, "changed"):
            freeze(folder, self.dataset, [self.item], 4, None)

    def test_only_own_results_visible_and_illegal_choices_fail(self):
        table = self.targets["R17"]
        labels = {i: k for k, i in self.item["menu"].items()}
        table[1].metrics["p99_ms"] = 98765
        table[2].metrics["p99_ms"] = 99887
        feedback = {labels[1]: table[1].metrics}
        msg = next_prompt(self.item, feedback, 4)
        self.assertIn("98765.00", msg)
        self.assertNotIn("99887", msg)
        self.assertNotIn(labels[STARTS["R17"]], msg.split("Allowed letters: ")[1].splitlines()[0])
        self.assertNotIn(labels[1], msg.split("Allowed letters: ")[1].splitlines()[0])
        for response, problem in (
            (reply(labels[STARTS["R17"]]), "repeat"),
            (reply(labels[1]), "repeat"),
            (reply("AA"), "invalid_choice"),
            (dict(reply("A"), model="other"), "unverified_model"),
            (dict(reply("A"), finish="length"), "invalid_choice"),
        ):
            self.assertEqual(decode(self.item, feedback, response, "version"), (None, problem))

    def test_failed_call_retries_the_same_prompt_and_replays_without_new_requests(self):
        label = next(k for k, i in self.item["menu"].items() if i != STARTS["R17"])
        for error in (
            ModelError("http_error", 503),
            ModelError("invalid_response"),
            ModelError("incomplete_stream"),
        ):
            with self.subTest(error=error):
                args = (self.data / str(error), self.item, self.targets["R17"], 1, self.request)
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
        client.complete_text.return_value = dict(reply("A"), model="different")
        result = trajectory(self.data / "changed", self.item, self.targets["R17"], 4, self.request, client)
        self.assertEqual(client.complete_text.call_count, 2)
        self.assertEqual(result["errors"], ["unverified_model", "unverified_model"])
        self.assertEqual(result["error"], "unverified_model")
        self.assertEqual(result["choices"], [])

    def test_resumption_and_bounded_retries(self):
        file = self.data / "answers.jsonl"
        labels = [k for k, i in self.item["menu"].items() if i != STARTS["R17"]]
        client = Mock()
        args = (file, self.item, self.targets["R17"], 3, self.request)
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
        self.targets["R17"][result["choices"][0]].metrics["p99_ms"] += 100
        with self.assertRaisesRegex(ValueError, "unexpected"):
            trajectory(*args)

    def test_cli_and_offline_score(self):
        client = Mock(model="m", protocol="responses", endpoint_sha256="abc", reasoning_effort="low")

        def choose(msg, **kwargs):
            return reply("FINAL=" + msg.split("Allowed letters: ")[1][0])

        client.complete_text.side_effect = choose
        args = [str(self.data), "--tasks", "R17", "--seeds", "11"]
        with (
            patch.object(decision, "load_model", return_value=client) as profile,
            patch("sys.stdout", new=StringIO()),
        ):
            infer = ["decide", "infer", *args, "--expected-model", "version"]
            with patch("sys.argv", [*infer, "--profile", "lab", "--effort", "low"]):
                decision.main()
                decision.main()
                profile.assert_called_with("lab", reasoning_effort="low")
                self.assertTrue(decision.INSTRUCTIONS.strip())
                with (
                    patch.object(decision, "INSTRUCTIONS", "changed"),
                    self.assertRaisesRegex(ValueError, "transport changed"),
                ):
                    decision.main()
                for field in ("model", "protocol", "endpoint_sha256", "reasoning_effort"):
                    with (
                        self.subTest(field=field),
                        patch.object(client, field, "changed"),
                        self.assertRaisesRegex(ValueError, "transport changed"),
                    ):
                        decision.main()
            self.assertEqual(client.complete_text.call_count, 4 * len(DEFAULT_MODES))
            profile.reset_mock()
            logs = self.data / "study"
            old = logs / "grid.csv"
            old.write_text("archived")
            with patch("sys.argv", ["decide", "score", *args]):
                decision.main()
                with patch("sys.stderr", new=StringIO()), self.assertRaises(SystemExit):
                    decision.main()
            with (
                patch("sys.argv", ["decide", "score", *args, "--output", str(logs / "nested")]),
                patch("sys.stderr", new=StringIO()),
                self.assertRaises(SystemExit),
            ):
                decision.main()
            self.assertFalse((logs / "nested").exists())
            with patch("sys.argv", ["decide", "score", *args, "--output", str(self.data / "check")]):
                decision.main()
            self.assertEqual(old.read_text(), "archived")
            self.assertEqual(
                (self.data / "study-scores/grid.csv").read_bytes(),
                (self.data / "check/grid.csv").read_bytes(),
            )
            profile.assert_not_called()
        with (self.data / "study-scores" / "grid.csv").open() as f:
            grid = list(csv.DictReader(f))
        self.assertEqual(len(grid), 48 + 1 + 12 + 12)
        self.assertEqual(
            set(grid[0]),
            {
                "service",
                "role",
                "task",
                "rate",
                "burst",
                "config",
                "period_ms",
                "weight",
                "ever_won",
                "feasible",
                *METRICS,
            },
        )
        with (self.data / "study-scores" / "windows.csv").open() as f:
            self.assertEqual(len(list(csv.DictReader(f))), 48 * 3 + 1 + 24 * 5)
        self.assertEqual({r["service"] for r in grid}, {"redis"})
        self.assertEqual({r["task"] for r in grid}, set(TRAIN) | {"R17"})
        self.assertNotIn("private-", str(grid))
        with (self.data / "study-scores" / "history.csv").open() as f:
            history = list(csv.DictReader(f))
        self.assertEqual(len(history), 4 + 2 * 8)
        self.assertEqual(sum(int(r["hidden"]) for r in history), 8)
        self.assertEqual({r["source"] for r in history}, set(TRAIN))
        self.assertNotIn("private-", str(history))
        with (self.data / "study-scores" / "steps.csv").open() as f:
            steps = list(csv.DictReader(f))
        self.assertEqual(len(steps), (len(DEFAULT_MODES) + 3) * 5)
        self.assertTrue(all(int(r["config"]) == STARTS["R17"] for r in steps if r["step"] == "0"))
        result = self.data / "study-scores" / "matrix" / "within-5pct"
        replica = self.data / "study-scores" / "validation" / "within-5pct"
        with (result / "paths.csv").open() as f, (replica / "paths.csv").open() as g:
            a, b = list(csv.DictReader(f)), list(csv.DictReader(g))
        self.assertEqual(len(a), len(DEFAULT_MODES) + 4)
        self.assertEqual(len({r["candidate"] for r in a if r["seed"]}), 1)
        self.assertTrue(a[0]["candidate"])
        self.assertEqual({r["service"] for r in a + b}, {"redis"})
        with (self.data / "study-scores" / "menus.csv").open() as f:
            self.assertEqual(len(list(csv.DictReader(f))), len(GRID))
        self.assertEqual([r["choices"] for r in a], [r["choices"] for r in b])
        self.assertNotEqual(a[0]["limit_ms"], b[0]["limit_ms"])
        self.assertEqual(len((result / "paired.csv").read_text().splitlines()), 4)
        for order in baselines(self.sources, {"rate": 144000, "burst": 0}, start=STARTS["R17"]).values():
            self.assertEqual(set(order), set(range(12)) - {STARTS["R17"]})


class ScoringTests(TestCase):
    def setUp(self):
        self.table = {
            i: Evidence({"p99_ms": ms, "ontime_pct": 99, "batch_p05": 3500}, ())
            for i, ms in enumerate([100, 105, 1, 115, 120, 130])
        }
        self.table[2].metrics["batch_p05"] = 3499

    def test_hit_miss_and_censoring(self):
        for choices, first, cost in (([2, 1], 2, 2), ([2, 3, 4], None, 4), ([2, 4], None, None)):
            row = evaluate(self.table, choices, 3, 0.05, start=REF)
            self.assertEqual((row["first"], row["cost"], row["violations"]), (first, cost, 1))
        self.assertIsNone(evaluate(self.table, [2], 3, 0.05, start=REF)["hit2"])
        self.assertEqual(evaluate(self.table, [1], 3, 0.05, start=REF)["hit3"], 1)
        for choices in ([3, 3], [REF], [0, 1, 2, 3]):
            with self.assertRaises(ValueError):
                evaluate(self.table, choices, 3, 0.05, start=REF)
        for x in self.table.values():
            x.metrics["ontime_pct"] = 98
        with self.assertRaisesRegex(ValueError, "no feasible"):
            evaluate(self.table, [], 3, 0.05, start=REF)

    def test_stop_trials_exclude_later_choices_and_miss_penalty(self):
        for choices, expected in (([0, 2, 3], 1), ([2, 3, 4], 3), ([2], None), ([2, 0], 2)):
            with self.subTest(choices=choices):
                self.assertEqual(evaluate(self.table, choices, 3, 0.05, start=REF)["stop_trials"], expected)
        self.table[REF].metrics["p99_ms"] = 100
        self.assertEqual(evaluate(self.table, [0], 3, 0.05, start=REF)["stop_trials"], 0)

    def test_candidate_seen_before_stop_after_stop_or_incomplete(self):
        for choices, first, tried in (
            ([0], 1, 1),
            ([1, 0], 2, 0),
            ([1], None, 0),
            ([3], None, None),
            ([2, 3, 4], None, 0),
        ):
            result = evaluate(self.table, choices, 3, 0.05, start=REF)
            stats = candidate_stats(0, self.table, choices, result)
            self.assertEqual(
                stats,
                {"candidate": 0, "candidate_good": 1, "candidate_first": first, "candidate_by_stop": tried},
            )

    def test_token_accounting_stops_at_hit_or_exhaustion(self):
        path = {"first_try_steps": 1, "through_step": [50, 170, 260]}
        for choices, stop, first in (
            ([0, 2, 3], 50, 1),
            ([2, 1, 3], 170, None),
            ([2, 3, 4], 260, None),
            ([2, 3], None, None),
        ):
            result = evaluate(self.table, choices, 3, 0.05, start=REF)
            self.assertEqual(search_usage(path, result, 3), {"first_try_cost": first, "stop_tokens": stop})

    def test_random_curve_and_reference(self):
        result = random_search(self.table, 2, 0.05, start=REF)
        self.assertAlmostEqual(result["hit1"], 0.4)
        self.assertAlmostEqual(result["hit2"], 0.7)
        self.assertAlmostEqual(result["cost"], 1.9)
        self.assertAlmostEqual(result["stop_trials"], 1.6)
        self.table[REF].metrics["p99_ms"] = 100
        self.assertEqual(random_search(self.table, 2, 0.05, start=REF)["cost"], 0)
        self.assertEqual(evaluate(self.table, [], 2, 0.05, start=REF)["first"], 0)

    def test_early_failures_contribute_to_observed_rounds_and_bounds(self):
        rows = [
            {"task": "t", "seed": 1, "mode": "none", "start": REF, "choices": [2]},
            {"task": "t", "seed": 2, "mode": "none", "start": REF, "choices": [0, 1, 2]},
        ]
        with TemporaryDirectory() as tmp:
            summary = report("redis", Path(tmp), {"t": self.table}, rows, 3, 0.05, {}, ["none"])[0]
        self.assertEqual(summary["stop_trials"], 1)
        self.assertEqual(summary["hit1"], 0.5)
        self.assertEqual(summary["hit1_n"], 2)
        self.assertEqual(summary["hit2_n"], 1)
        self.assertEqual((summary["hit2_low"], summary["hit2_high"]), (0.5, 1.0))
        self.assertEqual((summary["cost_low"], summary["cost_high"]), (1.5, 2.5))

    def test_unknown_pair_is_bounded_not_imputed(self):
        rows = [
            {"task": "T", "seed": 1, "mode": "absolute", "tested": 2, "cost": None, "hit4": None},
            {"task": "T", "seed": 1, "mode": "winner", "tested": 4, "cost": 3, "hit4": 1},
        ]
        result = compare(rows, "absolute", "winner", 4)
        self.assertIsNone(result["cost_delta"])
        self.assertEqual((result["delta_low"], result["delta_high"]), (0, 2))

    def test_match_seeds_then_average_tasks(self):
        rows = []
        for task, seed, a, b in (("x", 1, 1, 2), ("x", 2, 1, 2), ("y", 1, 5, 2), ("y", 2, None, 1)):
            for mode, cost in (("absolute", a), ("winner", b)):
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
        result = compare(rows, "absolute", "winner", 4)
        self.assertEqual(result["hit2_pairs"], 3)
        self.assertEqual(result["hit2_delta"], -0.5)
        self.assertEqual((result["hit2_low"], result["hit2_high"]), (-0.5, -0.25))
        self.assertEqual(result["paired"], 3)
        self.assertEqual(result["cost_delta"], 1)
        self.assertEqual(result["stop_trials_delta"], 0.5)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            compare([*rows, rows[0]], "absolute", "winner", 4)
        with self.assertRaisesRegex(ValueError, "unmatched"):
            compare(rows[:-1], "absolute", "winner", 4)
