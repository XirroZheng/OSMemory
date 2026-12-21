"""One comparison policy for archived and indexed readings."""

from collections import defaultdict

from model import observation_key


def observation_result(a, b):
    """Compare two loaded observations with the same policy as an archive comparison."""
    if not a or not b or observation_key(a) != observation_key(b):
        return "no_matching_observation"
    if a["status"] != "ok" or b["status"] != "ok":
        return "reading_unavailable"
    if a["source"] != b["source"] or type(a["value"]) is not type(b["value"]):
        return "source_changed"
    return "unchanged" if a["value"] == b["value"] else "changed"


def _observations(left, right):
    def index(rows):
        return {observation_key(r): r for r in rows}

    before, after = index(left), index(right)
    items = []
    counts = {"changed": 0, "unchanged": 0, "not_comparable": 0}
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key), after.get(key)
        result = observation_result(a, b)
        counts[result if result in counts else "not_comparable"] += 1
        items.append({"parameter_id": key[0], "before": a, "after": b, "result": result})
    return {"counts": counts, "items": items}


def gap_status(manifest, key):
    """Prefix scope applies even when discovery expanded to zero or unrelated names."""
    selection = manifest["selection"]
    selectors = selection["selectors"]
    prefixes = tuple(selectors.get("include_prefixes", ()))
    if key.startswith(tuple(selectors.get("exclude_prefixes", ()))):
        return "not_requested"
    if not key.startswith(prefixes) and (prefixes or selection["mode"] == "explicit"):
        return "not_requested"
    return "discovery_incomplete" if manifest["issues"] else "not_discovered"


def selection_scope(manifest):
    selection = manifest["selection"]
    return {k: selection[k] for k in ("mode", "sources", "selectors")}


class SelectionView:
    """Look up multiple gaps in one round without rescanning all discovered names per gap."""
    def __init__(self, manifest):
        self.scope = selection_scope(manifest)
        self.discovered = set(manifest["selection"]["discovered_ids"])
        self.names = defaultdict(list)
        for name, resolved in manifest["selection"]["resolved_ids"].items():
            self.names[resolved].append(name)

    def for_key(self, key):
        return dict(self.scope, requested_as=self.names.get(key, []), discovered=key in self.discovered)


def coverage(manifest, key, rows):
    selection = SelectionView(manifest).for_key(key)
    skipped = [item for item in manifest["skipped"] if item["parameter_id"] == key]
    gap = None if rows or skipped else gap_status(manifest, key)
    requested = True if selection["requested_as"] or selection["discovered"] else None
    if gap == "not_requested":
        requested = False
    return {"requested": requested, "selection": selection, "observations": len(rows), "skipped": skipped,
            "gap": gap,
            "snapshot_status": manifest["status"], "issues": manifest["issues"]}


def _coverage_by_key(manifest, rows):
    """Coverage is per parameter. Value comparison stays per concrete instance."""
    covered = {}
    targets = defaultdict(dict)
    for row in rows:
        key, *identity = observation_key(row)
        targets[key][tuple(identity)] = row["status"]
        item = covered.setdefault(row["parameter_id"], {"ok": 0, "read_error": 0})
        item[row["status"]] += 1
    for item in covered.values():
        item["status"] = ("ok" if not item["read_error"] else
                          "read_error" if not item["ok"] else "partial")
    for skip in manifest["skipped"]:
        covered[skip["parameter_id"]] = {"status": "skipped", "skip": skip}
    return covered, targets


def compare(before, after, left, right, parameter_id=None):
    """Use the same evidence for whole archives and individual indexed parameters."""
    if parameter_id is not None:
        left = [row for row in left if row["parameter_id"] == parameter_id]
        right = [row for row in right if row["parameter_id"] == parameter_id]
    result = {"before": before["snapshot_id"], "after": after["snapshot_id"], **_observations(left, right)}
    a, old_targets = _coverage_by_key(before, left)
    b, new_targets = _coverage_by_key(after, right)
    old_scope, new_scope = selection_scope(before), selection_scope(after)
    if old_scope != new_scope:
        result["selection_change"] = {"before": old_scope, "after": new_scope}
    keys = {parameter_id} if parameter_id is not None else a.keys() | b.keys()
    changes = []
    for key in sorted(keys):
        old = a.get(key) or {"status": gap_status(before, key)}
        new = b.get(key) or {"status": gap_status(after, key)}
        targets_changed = old_targets.get(key) != new_targets.get(key)
        if old != new or targets_changed:
            changes.append({"parameter_id": key, "before": old, "after": new,
                            "target_coverage_changed": targets_changed})
    result["coverage_changes"] = changes
    result["coverage_counts"] = {"changed": len(changes), "unchanged": len(keys) - len(changes)}
    if parameter_id is not None:
        result.update(parameter_id=parameter_id, before_coverage=coverage(before, parameter_id, left),
                      after_coverage=coverage(after, parameter_id, right))
    return result
