"""Render selected data for the model. Keep source identifiers in a separate audit trail."""


def render_history(selected, *, labels, describe, values, repeat_value=None):
    """Preserve the caller's menu order, independent of rank and retrieval priority."""
    lines, trace = [], []
    for workload, source in selected.items():
        if source.winner not in source.rows or not source.rows.keys() <= labels.keys():
            raise ValueError("each source needs a selected winner and known menu labels")
        lines.append(f"Source {describe(workload)}")
        for key, label in labels.items():
            if key not in source.rows:
                continue
            evidence = source.rows[key]
            is_winner = key == source.winner
            reference = None if is_winner else source.rows[source.winner].metrics
            content = values(evidence.metrics, reference)
            if repeat_value is not None:
                content += " " + " ".join(repeat_value(s.trial.metrics) for s in evidence.samples)
            lines.append(("*" if is_winner else "") + label + " " + content)
            trace.append(
                {
                    "source": workload,
                    "config": key,
                    "winner": is_winner,
                    "trials": [s.trial.trial_id for s in evidence.samples],
                    "snapshots": [[s.before, s.after] for s in evidence.samples],
                }
            )
    return "\n".join(lines) or "No history.", trace


def render_trials(trials, *, labels, config_key, values):
    """Expose measured outcomes in caller order. Keep archive identity out of the text."""
    lines, trace, seen = [], [], set()
    for sample in trials:
        trial = sample.trial
        key = config_key(trial.settings)
        if key in seen or key not in labels:
            raise ValueError("expected distinct trials with known menu labels")
        seen.add(key)
        lines.append(f"{labels[key]} {values(trial.metrics)}")
        trace.append({"trial": trial.trial_id, "snapshots": [sample.before, sample.after], "config": key})
    return "\n".join(lines), trace
