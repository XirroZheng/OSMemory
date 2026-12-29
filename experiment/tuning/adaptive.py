"""Paired anytime replay. Only the chosen measurements enter an arm's next decision."""

import argparse
import json
import random
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from statistics import mean

from client import load_model

from . import bayes, reuse
from .dataset import check_records, features
from .online import decide, menu_labels, model_request, save, single_choice, source_bank
from .protocol import GRID, METRICS, PATTERNS, REF, digest, rank
from .scoring import threshold

MODELS = ("current", "self", "pair", "full", "direct")
RULES = ("reuse", "prior_gap", "top2", "top4", "bo")
LIMIT, WINDOW = 4, 5.43
DEADLINES = (12, 18, 22, 30, 60, 120, 180, 300)
SEED = 91229
STOP = -1


def read(file):
    return json.loads(file.read_text())


def question(method, labels, a, seen, remaining=()):
    """A is historical. Seen contains only this trajectory's revealed B samples."""
    start = next(iter(seen))
    f = seen[start].features
    menu = " ".join(f"{label}={'/'.join(map(str, GRID[i]))}" for i, label in labels.items())
    lines = [
        f"Tune {f['service']} at {f['rate']} GET/s, {PATTERNS[f['burst']]}. A busy batch job "
        "shares one logical CPU, weight 100, uncapped.",
        "Aim for fresh median p99 within 5% of the best feasible setting, using as few tests as "
        "possible. Feasible: on-time >=99% (100ms), batch progress p05 >=3500. The host deploys "
        "the best feasible current measurement by p99, or the smallest constraint deficit.",
        "Menu label=CPU period ms/weight/quota percent: " + menu,
        "Columns: label p99_ms ontime_pct batch_p05 [throttled_pct pressure_pct].",
    ]

    def row(i, metrics, columns):
        return labels[i] + " " + " ".join(f"{metrics[k]:.6f}" for k in columns)

    past = []
    if method != "current":
        lines.append("Past same workload, medians of 5 windows. Initial setting:")
        past.append(start)
        lines.append(row(start, a[start].metrics, METRICS[:3]))
        if method in ("pair", "full", "direct"):
            alt = reuse.path(a, start)[1]
            past.append(alt)
            lines.append("Best past alternative: " + row(alt, a[alt].metrics, METRICS[:3]))
        if method in ("full", "direct"):
            lines.append("Remaining past settings:")
            for i in labels:
                if i not in past:
                    past.append(i)
                    lines.append(row(i, a[i].metrics, METRICS[:3]))
    lines.append(f"Current single measurements in order ({len(seen)} of {LIMIT} tests used):")
    lines.extend(row(i, trial.metrics, METRICS) for i, trial in seen.items())
    allowed = {"A00": STOP, **{v: i for i, v in labels.items() if i not in seen}}
    if remaining:
        lines.append("Previous unexecuted plan: " + ",".join(labels[i] for i in remaining))
    lines.append("Choose FINAL=A00 to stop if further tests seem unnecessary.")
    if method == "direct":
        lines.append("Otherwise choose one untested label to measure next. Return only FINAL=Axx.")
    else:
        count = LIMIT - len(seen)
        lines.append(
            f"Otherwise plan exactly {count} distinct untested settings in priority order. "
            "Use the available history and current feedback. Only the first will be tested now. "
            "After each result you may keep, revise or cancel the rest. Return only FINAL="
            + ",".join(("Axx", "Ayy", "Azz")[:count]) + " with actual labels."
        )
    lines.append("Allowed: " + " ".join(allowed))
    evidence = dict(history=[s.trial.trial_id for i in past for s in a[i].samples],
                    measured=[t.trial_id for t in seen.values()], remaining=list(remaining))
    return "\n".join(lines), allowed, evidence


def parse_plan(allowed, reply, expected):
    """Accept only an explicit stop or a complete, legal ordering of remaining trials."""
    if "error" in reply or reply.get("model") != expected:
        return single_choice(allowed, reply, expected)
    text = reply["raw"].strip()
    if text.count("FINAL=") == 1:
        text = text.splitlines()[-1].strip().removeprefix("FINAL=")
    labels = [v.strip() for v in text.split(",")]
    tested = len(GRID) - (len(allowed) - 1)  # A00 does not represent a setting
    if reply["finish"] != "stop":
        return None, "invalid_choice"
    if labels == ["A00"]:
        return [STOP], None
    if len(labels) != LIMIT - tested or len(set(labels)) != len(labels) or any(
        v not in allowed or allowed[v] == STOP for v in labels
    ):
        return None, "invalid_choice"
    return [allowed[v] for v in labels], None


def baseline(method, a, observed):
    start = next(iter(observed))
    if method == "bo":
        return bayes.choose(observed)
    if method == "top2" and len(observed) == 2:
        return None
    if method == "reuse" or (
        method == "prior_gap" and reuse.hit(a[start].metrics, threshold(a, 0.05))
    ):
        return None
    if method not in ("top2", "top4", "prior_gap"):
        raise ValueError("unknown rule")
    return reuse.path(a, start)[len(observed)]


def trajectory(key, case, method, folder, request, client=None, recorded=None):
    service, task, block = key
    a, b = case
    prefix = f"{service}-{task}-{block}"
    labels = menu_labels(f"{SEED}-{prefix}")
    seen = {REF: reuse.sample(b[REF], block)}
    costs, logs, plans = [], [], []
    reason = "limit"
    while len(seen) < LIMIT:
        if method in MODELS:
            file = folder / f"{prefix}-{method}-{len(seen)}.json"
            tail = plans[-1][1:] if plans else []
            query = question(method, labels, a, seen, tail)
            parse = single_choice if method == "direct" else parse_plan
            choice = decide(file, query, request, None if file.exists() else client, parse=parse)
            if method == "direct" or choice is None:
                pick = choice
            else:
                plans.append(choice)
                pick = choice[0]
            record = read(file)
            if any(x["error"] == "unverified_model" for x in record["attempts"]):
                raise ValueError("unexpected response model")
            logs.append(digest(record))
            costs.append(sum(x["reply"]["seconds"] for x in record["attempts"]))
            if pick in (STOP, None):
                reason = "stop" if pick == STOP else "failed"
                break
        else:
            before = time.perf_counter()
            pick = baseline(method, a, {i: t.metrics for i, t in seen.items()})
            elapsed = time.perf_counter() - before
            costs.append(elapsed if recorded is None else recorded[len(costs)])
            if pick is None:
                reason = "stop"
                break
        if pick not in b or pick in seen:
            raise ValueError("invalid next measurement")
        seen[pick] = reuse.sample(b[pick], block)
    return dict(service=service, task=task, block=block, method=method, tried=list(seen),
                costs=costs, logs=logs, plans=plans, reason=reason)


def budgets(tried, costs, window=WINDOW):
    """At each cap use the last completed prefix, even when the next decision is in flight."""
    times = [window]
    for cost in costs[:len(tried) - 1]:
        times.append(times[-1] + cost + window)
    result = {f"n{n}": min(n, len(tried)) for n in range(1, LIMIT + 1)}
    result.update({f"s{t}": sum(x <= t for x in times) for t in DEADLINES})
    return result


def evaluate(trace, case, c):
    a, b = case
    if features(c) != features(a):
        raise ValueError("scoring workload changed")
    tried = trace["tried"]
    metrics = {i: reuse.sample(b[i], trace["block"]).metrics for i in tried}
    limit = threshold(c, 0.05)
    rows = {}
    for budget, n in budgets(tried, trace["costs"]).items():
        j = min(tried[:n], key=lambda i: rank(metrics[i]))
        m = c[j].metrics
        rows[budget] = dict(n=n, deploy=j, success=int(reuse.hit(m, limit)),
                            feasible=int(not rank(m)[0]), ratio=m["p99_ms"] / (limit / 1.05))
    return rows


def run(folder, cases, inputs, client=None):
    plan, lock = folder / "plan.json", folder / "locked.json"
    if client is None and not lock.is_file():
        raise ValueError("missing decision lock")
    saved = read(plan) if plan.exists() else None
    req = model_request(client) if client else saved["request"]
    if client:
        req.update(instructions="Use only the supplied evidence. Return only the requested FINAL line.",
                   timeout=300)
    manifest = dict(inputs=inputs, request=req, methods=list(MODELS + RULES), seed=SEED, start=REF,
                    limit=LIMIT, window=WINDOW, deadlines=list(DEADLINES))
    if saved is None:
        folder.mkdir(mode=0o700, exist_ok=True)
        save(plan, manifest)
    elif manifest != saved:
        raise ValueError("inputs, model or protocol changed")
    frozen = read(lock) if lock.exists() else None
    if frozen is not None and client is not None:
        raise ValueError("already locked")
    jobs = [(key, m) for key in sorted(cases) for m in MODELS + RULES]
    random.Random(SEED).shuffle(jobs)
    traces = [None] * len(jobs)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {}
        for i, (key, m) in enumerate(jobs):
            times = frozen["traces"][i]["costs"] if frozen else None
            work = pool.submit(trajectory, key, cases[key], m, folder, req, client, times)
            futures[work] = i
        try:
            for n, work in enumerate(as_completed(futures), 1):
                traces[futures[work]] = work.result()
                if client and n % 24 == 0:
                    print(n, "/", len(jobs), flush=True)
        finally:
            for work in futures:
                work.cancel()
    result = dict(plan=digest(manifest), traces=traces)
    if client:
        save(lock, result)
    elif frozen != result:
        raise ValueError("replay differs from lock")
    return traces


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["infer", "score"])
    p.add_argument("archive", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--heldout", type=Path)
    args = p.parse_args()
    infer = args.action == "infer"
    if infer == bool(args.heldout):
        p.error("provide --heldout only for scoring")
    cases, envs, seen = reuse.load_grids(args.archive)
    inputs = {s: [digest(e) for e in pair] for s, pair in envs.items()}
    traces = run(args.output, cases, inputs, load_model() if infer else None)
    if infer:
        return
    grids, ids = {}, {}
    for s in inputs:
        table, env = source_bank(args.heldout / s / "validation", s, stage="validation")
        if env["seed"] in {e["seed"] for e in envs[s]}:
            raise ValueError("reused scoring seed")
        check_records(table, s, "heldout", None, seen)
        grids[s], ids[s] = table, digest(env)
    rows = []
    for trace in traces:
        s, w, b = trace["service"], trace["task"], trace["block"]
        outcome = evaluate(trace, cases[s, w, b], grids[s][w])
        rows.append(dict(service=s, task=w, block=b, method=trace["method"], outcomes=outcome))
    summary = {}
    for m in MODELS + RULES:
        group = [r["outcomes"] for r in rows if r["method"] == m]
        summary[m] = {k: mean(r[k]["success"] for r in group) for k in group[0]}
    save(args.output / "scores.json", dict(grids=ids, rows=rows, summary=summary))


if __name__ == "__main__":
    main()
