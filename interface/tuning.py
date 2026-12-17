"""Render selected data for the model. Keep source identifiers in a separate audit trail."""


def render_history(selected, *, labels, describe, values, mask=None):
    """Preserve the caller's menu order, independent of rank and retrieval priority."""
    lines, trace = [], []
    for workload, items in selected.items():
        if not items or not items.keys() <= labels.keys():
            raise ValueError("each source needs evidence with known menu labels")
        winner = next(iter(items))
        lines.append(f"Source {describe(workload)}")
        for key, label in labels.items():
            if key not in items:
                continue
            evidence = items[key]
            hidden = mask is not None and key != winner
            content = mask if hidden else values(evidence.metrics)
            lines.append(("*" if key == winner else "") + label + " " + content)
            trace.append(
                {
                    "source": workload,
                    "config": key,
                    "winner": key == winner,
                    "hidden": hidden,
                    "trials": [s.trial.trial_id for s in evidence.samples],
                    "snapshots": [[s.before, s.after] for s in evidence.samples],
                }
            )
    return "\n".join(lines) or "No history.", trace
