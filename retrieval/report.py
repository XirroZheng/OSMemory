"""Bounded retrieval evidence. No raw observations, transport policy or persistent state."""
from collections import Counter
from dataclasses import dataclass, field


@dataclass
class SearchStats:
    rounds: int = 0
    observations: Counter = field(default_factory=Counter)
    pairs: Counter = field(default_factory=Counter)
    excluded: Counter = field(default_factory=Counter)
    eligible: int = 0

    def scan(self, frames):
        for frame in frames:
            self.rounds += 1
            self.observations.update(event["status"] for event in frame["fields"].values())
            yield frame

    def summary(self, returned):
        return {"rounds": self.rounds, "field_statuses": dict(self.observations),
                "pair_statuses": dict(self.pairs), "excluded": dict(self.excluded),
                "eligible": self.eligible, "returned": returned, "has_more": self.eligible > returned}


def _endpoint(frame):
    return {k: frame[k] for k in ("snapshot_id", "finished_at", "boot_id")}


def evidence(candidate):
    """Keep exactly the ranking evidence and the identities required for a targeted reread."""
    item = {"kind": candidate["kind"], "ranking": candidate["ranking"]}
    if candidate["kind"] == "state":
        item["frame"] = _endpoint(candidate["frame"])
    else:
        item.update(before=_endpoint(candidate["before"]), after=_endpoint(candidate["after"]))
        for key in ("parameter_id", "elapsed_seconds", "intervening_rounds", "gap_statuses"):
            item[key] = candidate[key]
    return item
