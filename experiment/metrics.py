"""Aggregate only over eligible cases. Keep clusters together in paired comparisons."""
from collections import Counter, defaultdict
from math import ceil
from random import Random
from statistics import fmean


def _mean(values):
    values = [v for v in values if v is not None]
    return round(fmean(values), 4) if values else None


def _p95(values):
    return sorted(values)[ceil(len(values) * .95) - 1]


def summarize_offline(scores):
    columns = defaultdict(list)
    for row in scores:
        for key, value in row["metrics"].items():
            columns[key].append(value)
    summary = {k: dict(n=len(v), mean=_mean(v)) for k, v in columns.items()}
    for key in ("l4_full_ms", "l4_window_ms"):
        summary[key]["p95"] = round(_p95(columns[key]), 4)
    return summary


def _group(rows):
    full = [r for r in rows if r["label"] != "unknown"]
    gaps = [r for r in rows if r["label"] == "unknown"]
    answers = [r["result"] for r in rows]
    tokens = [r["usage"]["total_tokens"] for r in answers]
    times = [r["elapsed_ms"] for r in answers]
    by_pair = defaultdict(list)
    for r in full:
        by_pair[r["pair"]].append(r["score"]["correct"])
    pairs = {p: int(all(v)) for p, v in by_pair.items() if len(v) == 2}
    summary = dict(
        n=len(rows), full_n=len(full), masked_n=len(gaps), pairs_n=len(pairs),
        valid=_mean(r["score"]["valid"] for r in rows),
        full_accuracy=_mean(r["score"]["correct"] for r in full),
        paired_accuracy=_mean(pairs.values()),
        unknown_recall=_mean(r["score"]["correct"] for r in gaps),
        asserted_on_gap=_mean(r["score"]["predicted"] in ("steady", "drop") for r in gaps),
        false_unknown=_mean(r["score"]["predicted"] == "unknown" for r in full),
        grounded=_mean(r["score"]["grounded"] for r in rows),
        unsupported=_mean(r["score"]["unsupported"] for r in rows),
        evidence_delivered=_mean(r["score"]["delivered"] for r in rows),
        retrieval_use=_mean(any(c["operation"] == "retrieve" for c in a["tool_calls"]) for a in answers),
        tool_calls=_mean(len(a["tool_calls"]) for a in answers),
        evidence_bytes=_mean(r["supplied_bytes"] + r["result"]["tool_bytes"] for r in rows),
        http_rounds=_mean(a["rounds"] for a in answers),
        mean_prompt_tokens=_mean(r["usage"]["prompt_tokens"] for r in answers),
        mean_completion_tokens=_mean(r["usage"]["completion_tokens"] for r in answers),
        tokens_n=sum(v is not None for v in tokens), mean_tokens=_mean(tokens),
        elapsed_ms=_mean(times), p95_ms=_p95(times), stops=dict(Counter(a["stop_reason"] for a in answers)))
    return summary, pairs


def summarize_models(results, seed):
    groups = defaultdict(list)
    for row in results:
        groups[row["group"]].append(row)
    report = {"groups": {}, "paired_accuracy_delta": {}}
    pairs = {}
    for key in sorted(groups):
        report["groups"][key], pairs[key] = _group(groups[key])
    for a, b in (("B", "A"), ("C", "B"), ("D", "C"), ("C", "H")):
        if a not in pairs or b not in pairs:
            continue
        shared = sorted(pairs[a].keys() & pairs[b].keys())
        delta = [pairs[a][p] - pairs[b][p] for p in shared]
        ci = None
        if len(shared) >= 8:
            rng = Random(seed)
            means = sorted(fmean(rng.choices(delta, k=len(delta))) for _ in range(2000))
            ci = [round(means[49], 4), round(means[1949], 4)]
        report["paired_accuracy_delta"][f"{a}-{b}"] = dict(n=len(shared), mean=_mean(delta), ci95=ci)
    return report
