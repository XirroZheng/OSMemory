"""Assemble bounded, query-time evidence from chronological L3 frames."""
from collections import Counter

import model


def episodes(frames, change, compare, stats):
    if change is None:
        for frame in frames:
            yield {"kind": "state", "frame": frame}
        return

    key = change.parameter_id
    previous = None
    gaps = Counter()
    for frame in frames:
        if previous and previous["boot_id"] != frame["boot_id"]:
            previous = None
            gaps.clear()
        event = frame["fields"][key]
        if event["status"] != "ok":
            if previous is not None:
                gaps[event["status"]] += 1
            continue

        # Advance on EVERY success, even when a later filter will reject this pair.
        before, previous = previous, frame
        if before is None:
            continue
        missed, gaps = gaps, Counter()
        a = before["fields"][key]["observation"]
        b = event["observation"]
        result = compare(a, b)
        elapsed = (model.timestamp(b["observed_at"]) - model.timestamp(a["observed_at"])).total_seconds()
        if elapsed <= 0:
            result = "non_increasing_time"
        stats.pairs[result] += 1
        if result != "changed":
            continue
        yield {"kind": "change", "parameter_id": key, "before": before, "after": frame,
               "elapsed_seconds": elapsed, "intervening_rounds": missed.total(),
               "gap_statuses": dict(missed)}
