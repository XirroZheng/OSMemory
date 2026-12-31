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


def decide(model, labels, probe, view, take):
    f = probe.features
    prompt = (
        f"Tune {f['service']} {f['rate']} GET/s {PATTERNS[f['burst']]} with varying CPU competition. "
        "Minimize fresh p99_ms within 5% of the best feasible. Require ontime_pct >=99 and batch_p05 >=3500. "
        "Prefer fewer tests. Menu label=CPU period ms/weight/quota% "
        + " ".join(f"{v}={'/'.join(map(str, GRID[i]))}" for i, v in labels.items())
        + f"\nMeasured now {labels[REF]} {probe.metrics}. This counts as one test."
        + "\nPast traffic (burst 0 steady, 1 burst, 2 pulse) and observations, n repeats use medians: "
        + json.dumps(view, separators=(",", ":"))
        + "\nTake zero to three more distinct measurements. Stop early if ready. "
        "Reply only FINAL=Axx using a label measured on this task."
    )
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
    if (env["status"] or (env["service"], env["cap"], env["seed"]) != (service, cap, seed)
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
        if (set(by_id) != set(r["trials"]) or len(now) != r["tests"] or not 1 <= len(now) <= 4
                or any(x.trial.workload != r["task"] for x in now)):
            raise ValueError("unmatched measurements")
        probe = by_id[r["trials"][0]].trial
        past = [x for x in samples if x.trial.block < step]
        if arm == "handoff" and r["epoch"] <= HALF:
            past = []
        labels = menu_labels(seed + step)
        view, evidence = history(arm, past, probe, labels)
        configs = {config_id(s.trial.settings) for s in now}
        if (config_id(probe.settings) != REF or len(configs) != len(now)
                or selection(r["response"], labels, configs, view) != (r["config"], r["reuse"])
                or digest(view) != r["view"] or evidence != r["evidence"]):
            raise ValueError("decision or historical evidence mismatch")
    return rows


def score(args):
    folder = args.output
    rows = audit(folder, args.service, args.cap, args.seed)
    args.output = folder / "acceptance"
    with measure.live(args) as take:
        grids = competition.collect(args, take, "C", set(), tasks=TASKS)
    outcomes = []
    for r in rows:
        table = grids[str(r["weight"])][r["task"]]
        feasible = [e.metrics["p99_ms"] for e in table.values() if not rank(e.metrics)[0]]
        m = table[r["config"]].metrics if r["config"] is not None else None
        success = int(bool(feasible and m and not rank(m)[0] and m["p99_ms"] <= 1.05 * min(feasible)))
        outcomes.append({k: v for k, v in r.items() if k not in ("evidence", "response", "trials", "view")} |
                        dict(success=success, no_feasible=int(not feasible), wrong_reuse=r["reuse"] * (1 - success)))
    save(folder / "results.json", dict(lock=digest(rows), outcomes=outcomes, checksum=digest(outcomes)))


def summarize(root):
    rows, storage, plans = [], {}, set()
    for s in SERVICES:
        folder = root / s
        data = json.loads((folder / "results.json").read_text())
        plan = json.loads((folder / "plan.json").read_text())
        plan.pop("schedule")
        plans.add(digest(plan))
        if (data["lock"] != digest(json.loads((folder / "locked.json").read_text()))
                or data["checksum"] != digest(data["outcomes"])):
            raise ValueError("modified run")
        rows.extend(dict(service=s, **r) for r in data["outcomes"])
        storage[s] = {a: sum(p.stat().st_size for p in (folder / a).rglob("*") if p.is_file()) for a in POST}
    if len(plans) != 1:
        raise ValueError("inconsistent model or budget")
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
    p.add_argument("action", choices=("run", "score", "summarize"))
    p.add_argument("output", type=Path)
    p.add_argument("--service", choices=SERVICES)
    p.add_argument("--binary", type=Path)
    p.add_argument("--load", type=Path)
    p.add_argument("--cap", type=int)
    p.add_argument("--seed", type=int)
    args = p.parse_args(argv)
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
