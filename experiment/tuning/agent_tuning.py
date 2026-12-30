"""Read-only tuning questions. Model tool calls select history and reveal B samples on demand."""

import re

from interface.tuning import TrialTools, render_history
from retrieval.tuning import restrict_candidates

from .dataset import features
from .online import menu_labels
from .protocol import GRID, METRICS, PATTERNS, REF, rank
from .recall import retrieve
from .reuse import sample


def build(a, b, block):
    probe = sample(b[REF], block)
    f = probe.features
    labels = menu_labels(f"agent-{f['service']}-{probe.workload}-{block}")
    ids = {v: k for k, v in labels.items()}
    bank = {w: t for w, t in a.items() if w != probe.workload}
    shortlist = retrieve(bank, probe, "unseen")
    matched = shortlist["selected"]
    now = {labels[i]: dict(label=labels[i], metrics=sample(b[i], block).metrics) for i in b if i != REF}

    def traffic(x):
        return f"{x['rate']} GET/s {PATTERNS[x['burst']]}"

    def values(m, keys=METRICS):
        return " ".join(f"{m[k]:.6g}" for k in keys)

    def view(w, arm):
        table = bank[w]
        if arm == "raw":
            rows = [f"{x.trial.block} {labels[i]} {values(x.trial.metrics)}"
                    for i, e in table.items() for x in e.samples]
            return dict(source=w, columns=["block", "label", *METRICS], rows=sorted(rows))
        keys = METRICS[:3] if arm == "table" else METRICS
        best = restrict_candidates(table, table, rank=rank, limit=3)
        text, _ = render_history({w: best}, labels=labels, describe=lambda k: traffic(features(bank[k])),
                                 values=lambda m, _: values(m, keys))
        return dict(source=w, columns=["label", *keys], medians=text, reference=values(table[REF].metrics, keys))

    def question(arm):
        if arm not in ("current", "raw", "table", "memory", "given"):
            raise ValueError("unknown arm")
        prompt = [
            f"Tune {f['service']} at {traffic(f)} sharing one CPU with a busy background job.",
            "Recommend one label whose fresh median p99 is within 5% of best feasible. Feasible means "
            "ontime_pct >=99 and batch_p05 >=3500. Prefer fewer tests. Any menu item is allowed.",
            "Menu label=CPU period ms/weight/quota% " +
            " ".join(f"{label}={'/'.join(map(str, GRID[i]))}" for i, label in labels.items()),
            f"Current reference {labels[REF]} {probe.metrics}. It counts as one test.",
            "At most 3 more distinct measurements, 6 total tool calls and 5 model turns including final. "
            "Total tool replies must fit 32 KiB. Stop early if ready. A past measurement is not a current one.",
            "Reply only FINAL=Axx@NOW for a label observed here, FINAL=Axx@Rnn to cite a returned "
            "past source containing that label, or FINAL=Axx@NONE for an unverified proposal.",
        ]
        history, desc, given = {}, "", None
        if arm == "given":
            given = view(matched["table_cpu"], arm)
            prompt.append(f"Past source, top three medians (* marks winner), reference shown separately. {given}")
        elif arm in ("raw", "table", "memory"):
            history = {w: view(w, arm) for w in bank}
            prompt.append("Past workloads " + ", ".join(f"{w} {traffic(features(t))}" for w, t in bank.items()))
            desc = "Choose a past workload. "
            if arm == "raw":
                desc += "Returns individual observations for all settings, five blocks."
            else:
                desc += "Returns three best median rows (* winner) and reference. nearest uses traffic."
                history["nearest"] = history[matched["table"]]
                if arm == "memory":
                    desc += " state matches traffic plus CPU pressure and throttling at the reference."
                    history["state"] = history[matched["table_cpu"]]

        def grade(answer, replies):
            past = [given] if given else []
            tested = [labels[REF]]
            for reply in replies:
                if reply["status"] == "ok":
                    if reply["operation"] == "measure":
                        tested.append(reply["data"]["label"])
                    else:
                        past.append(reply["data"])
            result = re.fullmatch(r"FINAL=(A\d{2})@(NOW|NONE|R\d+)", answer.strip())
            label, ref = result.groups() if result else ("", "NONE")
            support = (ref == "NOW" and label in tested) or any(
                row["source"] == ref and (arm == "raw" or label == labels[REF] or label in row["medians"]) for row in past)
            return dict(config=ids.get(label), first=ids.get(tested[1] if len(tested) > 1 else label),
                        tests=len(tested), cited=int(ref != "NONE"), supported=int(support and label in ids),
                        retrieved=int(bool(past)), winners=sorted({shortlist["candidates"][x["source"]][0] for x in past}))

        return "\n".join(prompt), TrialTools(now, history, description=desc), grade

    return question
