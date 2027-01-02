"""Empty-start sequential tuning. Each arm can only read the trials it actually ran."""

import argparse
import json
import random
import re
from collections import defaultdict
from pathlib import Path
from statistics import median
from time import monotonic

from client import ask, load_model
from interface.tuning import TrialTools
from memory import MemoryReader
from retrieval.tuning import Evidence, probe_distances

from . import competition, measure
from .agent import BUDGET
from .dataset import read_stage
from .online import menu_labels, save
from .paired import effect
from .protocol import GRID, METRICS, OBJECTIVE, PATTERNS, REF, config_id, digest, rank, trial_digest, workloads
from .recall import GROUPS
from .scoring import write_csv
from .services import SERVICES

TASKS = ("R21", "R23", "R24", "R26")
WEIGHTS = (100, 200, 200, 100, 200, 100, 100, 200)
HALF = len(WEIGHTS) // 2
ARMS = ("current", "winner", "table", "raw", "latest", "frozen", "memory", "handoff")
POST = (*ARMS, "reset")


def schedule(cap, seed):
    traffic = [x for x in workloads("matrix", cap) if x[0] in TASKS]
    for epoch, weight in enumerate(WEIGHTS, 1):
        order = traffic.copy()
        random.Random(seed + epoch).shuffle(order)
        for j, (w, rate, burst) in enumerate(order, 1):
            step = (epoch - 1) * len(TASKS) + j
            arms = list(ARMS if epoch <= HALF else POST)
            random.Random(seed + 100 + step).shuffle(arms)
            yield epoch, step, w, rate, burst, weight if TASKS.index(w) % 2 else 300 - weight, arms


def read(folder, service, arm):
    root = folder / arm / "memory"
    if not root.exists():
        return []
    return MemoryReader(root).trials(experiment=service, workloads=TASKS, objective=OBJECTIVE)


def history(arm, past, probe, labels):
    """Same traffic filter, then expose only the history authorized for this arm."""
    if arm == "current":
        return [], []
    bank = defaultdict(list)
    for x in past:
        t = x.trial
        if t.block >= probe.block or t.features["service"] != probe.features["service"]:
            raise ValueError("future or foreign observation")
        if arm != "frozen" or t.block <= len(TASKS):
            bank[t.workload].append(x)
    if not bank:
        return [], []
    f = probe.features

    def distance(w):
        other = bank[w][0].trial.features
        return other["burst"] != f["burst"], abs(other["rate"] - f["rate"]), w

    samples = bank[min(bank, key=distance)]
    if arm not in ("winner", "table", "raw"):
        refs = {x.trial.block: {REF: Evidence(x.trial.metrics, (x,))}
                for x in samples if config_id(x.trial.settings) == REF}
        gaps = probe_distances(refs, probe, config_key=config_id, groups=GROUPS)
        chosen = max(refs) if arm == "latest" else min(gaps, key=lambda b: (sum(gaps[b].values()), -b))
        samples = [x for x in samples if x.trial.block == chosen]
    groups = defaultdict(list)
    for x in samples:
        t = x.trial
        groups[config_id(t.settings), t.block if arm == "raw" else 0].append(x)
    fields = METRICS[:3] if arm in ("table", "winner") else METRICS
    rows = []
    for (i, b), group in groups.items():
        values = {k: median(x.trial.metrics[k] for x in group) for k in fields}
        rows.append(dict(label=labels[i], n=len(group), **values, **({"step": b} if b else {})))
    if arm == "winner":
        rows = [min(rows, key=lambda r: (rank(r), r["label"]))]
    return [samples[0].trial.features, rows], [x.trial.trial_id for x in samples]


class Measurements(TrialTools):
    """Validate labels and the three-test budget before running a live window."""

    def __init__(self, labels, take):
        super().__init__({v: k for k, v in labels.items() if k != REF}, {})
        self.take = take

    def for_question(self):
        return Measurements({i: k for k, i in self.samples.items()}, self.take)

    def definitions(self):
        tools = super().definitions()
        tools[0]["description"] = "Measure one new menu item. Up to three distinct additional measurements."
        return tools

    def invoke(self, name, arguments):
        reply = super().invoke(name, arguments)
        if reply["status"] == "ok":
            reply["data"] = self.take(reply["data"])
        return reply


def build_prompt(labels, probe, view):
    f = probe.features
    # Journal serialization sorts keys. Reproduce the live measurement's field order.
    metrics = {k: probe.metrics[k] for k in METRICS}
    return (
        f"Tune {f['service']} {f['rate']} GET/s {PATTERNS[f['burst']]} with varying CPU competition. "
        "Minimize fresh p99_ms within 5% of the best feasible. Require ontime_pct >=99 and batch_p05 >=3500. "
        "Prefer fewer tests. Menu label=CPU period ms/weight/quota% "
        + " ".join(f"{v}={'/'.join(map(str, GRID[i]))}" for i, v in labels.items())
        + f"\nMeasured now {labels[REF]} {metrics}. This counts as one test."
        + "\nPast traffic (burst 0 steady, 1 burst, 2 pulse) and observations, n repeats use medians: "
        + json.dumps(view, separators=(",", ":"))
        + "\nTake zero to three more distinct measurements. Stop early if ready. "
        "Reply only FINAL=Axx using a label measured on this task."
    )


def decide(model, labels, probe, view, take):
    prompt = build_prompt(labels, probe, view)
    result = ask(model, prompt, tools=Measurements(labels, take), budget=BUDGET, expected_model=model.model)
    result["prompt_digest"] = digest(prompt)
    if result["http_status"] in (401, 402, 403, 404) or result["stop_reason"] == "unverified_model":
        raise RuntimeError(f"model unavailable: {result['stop_reason']} {result['http_status']}")
    return result


def selection(response, labels, configs, view):
    match = re.fullmatch(r"FINAL=(A\d{2})", (response["answer"] or "").strip())
    config = next((i for i in configs if match and labels[i] == match[1]), None)
    if response["stop_reason"] not in ("rule", "stop"):
        config = None
    reuse = config is not None and config != REF and bool(view) and any(
        r["label"] == labels[config] for r in view[1])
    return config, int(reuse)


def episode(args, take, model, epoch, step, w, rate, burst, weight, arm):
    start = monotonic()
    root = args.output / arm / "memory"
    labels = menu_labels(args.seed + step)
    tested = {}

    def measure_one(i):
        sample = take(step, w, rate, burst, i, args.seed + 500 + step, root=root, batch_weight=weight)
        tested[i] = sample
        return dict(label=labels[i], metrics=sample.trial.metrics)

    rule = arm == "handoff" and epoch <= HALF
    before = monotonic()
    past = [] if rule or arm == "current" else read(args.output, args.service, arm)
    read_seconds = monotonic() - before
    measure_one(REF)
    probe = tested[REF].trial
    before = monotonic()
    view, evidence = history(arm, past, probe, labels)
    query_ms = round(1000 * (read_seconds + monotonic() - before), 3)
    if rule:
        for i in [k for k in labels if k != REF][:3]:
            measure_one(i)
        choice = min(tested, key=lambda i: (rank(tested[i].trial.metrics), i))
        response = dict(stop_reason="rule", answer="FINAL=" + labels[choice], usage=dict(total_tokens=0))
    else:
        response = decide(model, labels, probe, view, measure_one)
    config, reuse = selection(response, labels, tested, view)
    return dict(epoch=epoch, step=step, task=w, weight=weight, arm=arm, config=config,
                tests=len(tested), reuse=reuse, query_ms=query_ms,
                seconds=round(monotonic() - start, 3), tokens=response["usage"].get("total_tokens"),
                response=response, evidence=evidence, view=digest(view),
                trials=[x.trial.trial_id for x in tested.values()])


def run(args):
    model = load_model()
    rows = []
    failures = 0
    with measure.live(args) as take:
        save(args.output / "plan.json", dict(model=model.model, endpoint=model.endpoint_sha256,
             protocol=model.protocol, effort=model.reasoning_effort, budget=vars(BUDGET),
             schedule=list(schedule(args.cap, args.seed))))
        for epoch, step, w, rate, burst, weight, arms in schedule(args.cap, args.seed):
            for arm in arms:
                row = episode(args, take, model, epoch, step, w, rate, burst, weight, arm)
                save(args.output / f"{step:02}-{arm}.json", row)
                rows.append(row)
                if row["response"]["stop_reason"] != "rule":
                    failures = failures + 1 if row["config"] is None else 0
                    if failures >= 8:
                        raise RuntimeError("eight consecutive unavailable or invalid decisions")
    save(args.output / "locked.json", rows)


def audit(folder, service, cap, seed):
    env = json.loads((folder / "environment.json").read_text())
    rows = json.loads((folder / "locked.json").read_text())
    plan = json.loads((folder / "plan.json").read_text())
    expected = [(e, b, t, w, a) for e, b, t, _, _, w, arms in schedule(cap, seed) for a in arms]
    if (env["status"] or env["stage"] != "accumulation" or plan["budget"] != vars(BUDGET)
            or (env["service"], env["cap"], env["seed"]) != (service, cap, seed)
            or [tuple(r[k] for k in ("epoch", "step", "task", "weight", "arm")) for r in rows] != expected
            or digest(plan["schedule"]) != digest(list(schedule(cap, seed)))):
        raise ValueError("invalid sequence")
    bank = {a: read(folder, service, a) for a in POST}
    actual = {t: trial_digest(x for data in bank.values() for x in data if x.trial.workload == t) for t in TASKS}
    if actual != env["trials"]:
        raise ValueError("archive changed")
    for r in rows:
        arm, step = r["arm"], r["step"]
        samples = bank[arm]
        now = [s for s in samples if s.trial.block == step]
        by_id = {s.trial.trial_id: s for s in now}
        if ([x.trial.trial_id for x in now] != r["trials"] or len(now) != r["tests"] or not 1 <= len(now) <= 4
                or any(x.trial.workload != r["task"] for x in now)):
            raise ValueError("unmatched measurements")
        probe = by_id[r["trials"][0]].trial
        past = [x for x in samples if x.trial.block < step]
        if arm == "handoff" and r["epoch"] <= HALF:
            past = []
        labels = menu_labels(seed + step)
        view, evidence = history(arm, past, probe, labels)
        configs = {config_id(s.trial.settings) for s in now}
        response = r["response"]
        if arm == "handoff" and r["epoch"] <= HALF:
            order = [REF] + [i for i in labels if i != REF][:3]
            actual = [config_id(by_id[tid].trial.settings) for tid in r["trials"]]
            best = min(now, key=lambda x: (rank(x.trial.metrics), config_id(x.trial.settings)))
            if (order != actual or response["stop_reason"] != "rule"
                    or r["config"] != config_id(best.trial.settings)):
                raise ValueError("invalid handoff rule")
        elif (response["stop_reason"] == "rule"
              or response.get("model") not in (None, plan["model"])
              or (response["stop_reason"] == "stop" and response.get("model") != plan["model"])
              or response.get("prompt_digest") != digest(build_prompt(labels, probe, view))):
            raise ValueError("decision model or prompt changed")
        if (config_id(probe.settings) != REF or len(configs) != len(now)
                or selection(r["response"], labels, configs, view) != (r["config"], r["reuse"])
                or digest(view) != r["view"] or evidence != r["evidence"]
                or r != json.loads((folder / f"{step:02}-{arm}.json").read_text())):
            raise ValueError("decision or historical evidence mismatch")
    return rows


def score(args):
    folder = args.output
    rows = audit(folder, args.service, args.cap, args.seed)
    args.output = folder / "acceptance"
    with measure.live(args) as take:
        grids = competition.collect(args, take, "C", set(), tasks=TASKS)
    check_environment(folder)
    outcomes = evaluate(rows, grids)
    save(folder / "results.json", dict(lock=digest(rows), outcomes=outcomes, checksum=digest(outcomes)))


def check_environment(folder):
    run, acceptance = [json.loads((d / "environment.json").read_text())
                       for d in (folder, folder / "acceptance")]
    for key in ("service", "stage", "cap", "seed", "git", "status", "version", "kernel",
                "boot", "seconds", "warm", "python", "sha256"):
        if run[key] != acceptance[key]:
            raise ValueError(f"acceptance environment changed: {key}")
    return acceptance


def evaluate(rows, grids):
    outcomes = []
    for r in rows:
        table = grids[str(r["weight"])][r["task"]]
        feasible = [e.metrics["p99_ms"] for e in table.values() if not rank(e.metrics)[0]]
        m = table[r["config"]].metrics if r["config"] is not None else None
        success = int(bool(feasible and m and not rank(m)[0] and m["p99_ms"] <= 1.05 * min(feasible)))
        outcomes.append({k: v for k, v in r.items() if k not in ("evidence", "response", "trials", "view")} |
                        dict(success=success, no_feasible=int(not feasible), wrong_reuse=r["reuse"] * (1 - success)))
    return outcomes


def _verified_run(folder, service):
    """Replay the original lock and independently rescore archived acceptance trials."""
    env = check_environment(folder)
    rows = audit(folder, service, env["cap"], env["seed"])
    data = json.loads((folder / "results.json").read_text())
    grids, all_samples, assigned = {}, defaultdict(list), {}
    for weight in competition.WEIGHTS:
        stage = folder / "acceptance" / "C" / weight
        grid, _ = read_stage(stage, TASKS, "matrix", service, competition.BLOCKS)
        grids[weight] = grid
        for task, table in grid.items():
            for config, evidence in table.items():
                for sample in evidence.samples:
                    all_samples[task].append(sample)
                    assigned[weight, task, sample.trial.block, config] = sample.trial.trial_id
    # The aggregate digest spans both weights. Bind each trial to its scheduled condition too.
    jobs = competition.schedule("C", env["cap"], env["seed"], TASKS)
    with (folder / "acceptance" / "rows.jsonl").open() as stream:
        for (weight, (block, task, rate, burst, i, seed)), line in zip(jobs, stream, strict=True):
            row = json.loads(line)
            expected = (int(weight), block, task, rate, burst, i, seed, assigned[weight, task, block, i])
            keys = ("batch_weight", "block", "workload", "rate", "burst", "config", "seed", "trial")
            if tuple(row[k] for k in keys) != expected:
                raise ValueError("acceptance schedule or weight changed")
    if {t: trial_digest(xs) for t, xs in all_samples.items()} != env["trials"]:
        raise ValueError("acceptance archive changed")
    outcomes = evaluate(rows, grids)
    if (data["lock"] != digest(rows) or data["checksum"] != digest(outcomes)
            or data["outcomes"] != outcomes):
        raise ValueError("decision lock or acceptance scores changed")
    return rows, grids, outcomes


def verify(folder, service):
    return _verified_run(folder, service)[2]


def budget_curve(samples, grid):
    """Pick from visible measurements only. Keep the first on ties and carry forward early stops."""
    ids = [config_id(x.trial.settings) for x in samples]
    if not 1 <= len(ids) <= 4 or ids[0] != REF or len(set(ids)) != len(ids):
        raise ValueError("expected reference followed by up to three distinct measurements")
    best = min((e.metrics["p99_ms"] for e in grid.values() if not rank(e.metrics)[0]), default=None)
    points = []
    for n in range(1, 5):
        selected = min(samples[:n], key=lambda x: rank(x.trial.metrics))
        i = config_id(selected.trial.settings)
        e = grid[i]
        passed = sum(not rank(x.trial.metrics)[0] for x in e.samples)
        success = int(best is not None and not rank(e.metrics)[0] and e.metrics["p99_ms"] <= 1.05 * best)
        points.append(dict(config=i, tests=min(n, len(ids)), success=success,
                           passing_windows=passed, windows=len(e.samples)))
    return points


def _check_plans(root):
    plans = set()
    for service in SERVICES:
        plan = json.loads((root / service / "plan.json").read_text())
        plan.pop("schedule")
        plans.add(digest(plan))
    if len(plans) != 1:
        raise ValueError("inconsistent model or budget")


def budgets(root):
    """Replay both phases. The host can still use measured feedback if the agent's final reply failed."""
    _check_plans(root)
    phases = {phase: defaultdict(dict) for phase in ("early", "late")}
    for service in SERVICES:
        folder = root / service
        rows, grids, outcomes = _verified_run(folder, service)
        records = {arm: {x.trial.trial_id: x for x in read(folder, service, arm)} for arm in POST}
        for r, final in zip(rows, outcomes, strict=True):
            arm = r["arm"]
            samples = [records[arm][tid] for tid in r["trials"]]
            grid = grids[str(r["weight"])][r["task"]]
            key = service, r["task"], r["epoch"]
            groups = phases["early" if r["epoch"] <= HALF else "late"]
            groups[arm][key] = budget_curve(samples, grid), final
    return {phase: _budget_summary(groups) for phase, groups in phases.items()}


def _budget_summary(groups):
    summary = {}
    for arm, rows in groups.items():
        points = []
        for n in range(4):
            counts = [curve[n] for curve, _ in rows.values()]
            delta = {k: curve[n]["success"] - groups["current"][k][0][n]["success"]
                     for k, (curve, _) in rows.items()}
            totals = {k: sum(x[k] for x in counts) for k in ("success", "tests", "passing_windows", "windows")}
            points.append(dict(budget=n + 1, **totals, delta_vs_current_pp=effect(delta)))
        finals = [final for _, final in rows.values()]
        summary[arm] = dict(n=len(rows), prefixes=points, final_success=sum(r["success"] for r in finals),
                            invalid=sum(r["config"] is None for r in finals))
    return summary


def summarize(root):
    _check_plans(root)
    rows, storage = [], {}
    for s in SERVICES:
        folder = root / s
        rows.extend(dict(service=s, **r) for r in verify(folder, s))
        storage[s] = {a: sum(p.stat().st_size for p in (folder / a).rglob("*") if p.is_file()) for a in POST}
    report = {}
    for phase, epochs, arms in (("early", range(1, HALF + 1), ARMS), ("late", range(HALF + 1, len(WEIGHTS) + 1), POST)):
        keys = {(s, t, e) for s in SERVICES for t in TASKS for e in epochs}
        group = {a: {(r["service"], r["task"], r["epoch"]): r for r in rows
                     if r["arm"] == a and r["epoch"] in epochs} for a in arms}
        if (any(g.keys() != keys for g in group.values())
                or sum(r["epoch"] in epochs for r in rows) != len(arms) * len(keys)):
            raise ValueError("incomplete pairs")
        counts = {}
        for a, g in group.items():
            counts[a] = {k: round(sum(r[k] for r in g.values()), 3) for k in
                         ("success", "tests", "reuse", "wrong_reuse", "no_feasible", "query_ms", "seconds")}
            counts[a].update(invalid=sum(r["config"] is None for r in g.values()),
                             tokens=sum(r["tokens"] or 0 for r in g.values()),
                             unreported=sum(r["tokens"] is None for r in g.values()))
        contrasts = {}
        for a, b in [("memory", a) for a in arms if a not in ("memory", "handoff")] + (
                [("handoff", "reset"), ("handoff", "memory")] if phase == "late" else []):
            contrasts[f"{a}-{b}"] = effect({k: group[a][k]["success"] - group[b][k]["success"] for k in keys})
        report[phase] = dict(n=len(keys), counts=counts, delta_and_interval_pp=contrasts)
    write_csv(None, root / "paired.csv", rows)
    save(root / "summary.json", dict(storage_bytes=storage, **report))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("run", "score", "summarize", "verify", "budgets"))
    p.add_argument("output", type=Path)
    p.add_argument("--service", choices=SERVICES)
    p.add_argument("--binary", type=Path)
    p.add_argument("--load", type=Path)
    p.add_argument("--cap", type=int)
    p.add_argument("--seed", type=int)
    args = p.parse_args(argv)
    if args.action == "budgets":
        print(json.dumps(budgets(args.output), sort_keys=True))
        return
    if args.action == "verify":
        for service in SERVICES:
            print(service, len(verify(args.output / service, service)), "verified decisions")
        return
    if args.action == "summarize":
        return summarize(args.output)
    if not all((args.service, args.binary, args.load, args.cap, args.seed)):
        p.error("missing service, binary, load, cap or seed")
    args.binary = args.binary.absolute()
    args.load = args.load.resolve(strict=True)
    args.mode, args.warm, args.seconds = "accumulation", 1, 4
    (run if args.action == "run" else score)(args)


if __name__ == "__main__":
    main()
