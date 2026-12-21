"""Render selected data for the model. Keep source identifiers in a separate audit trail."""


def render_history(selected, *, labels, describe, values, hidden_keys=(), mask="?"):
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
            hidden = key in hidden_keys
            reference = (
                None if is_winner or source.winner in hidden_keys else source.rows[source.winner].metrics
            )
            content = mask if hidden else values(evidence.metrics, reference)
            lines.append(("*" if is_winner else "") + label + " " + content)
            trace.append(
                {
                    "source": workload,
                    "config": key,
                    "winner": is_winner,
                    "hidden": hidden,
                    "trials": [s.trial.trial_id for s in evidence.samples],
                    "snapshots": [[s.before, s.after] for s in evidence.samples],
                }
            )
    return "\n".join(lines) or "No history.", trace
