"""Project evidence to JSON, retaining identities and whole values within a response budget."""
from dataclasses import dataclass
import hmac
import json


class Rejected(Exception):
    """Only fixed error codes may cross the interface."""


def wire(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()


def pick(source, *keys):
    return {key: source[key] for key in keys if key in source}


def failure(operation, code):
    return {"status": "error", "operation": operation, "data": None, "meta": {}, "error": code}


@dataclass(frozen=True, kw_only=True)
class Limits:
    max_parameters: int = 32
    max_records: int = 50
    max_top_k: int = 10
    max_bytes: int = 65536

    def __post_init__(self):
        if any(type(v) is not int or v < 1 for v in vars(self).values()) or self.max_bytes < 512:
            raise ValueError("invalid limits or response budget below 512 bytes")


def endpoint(row):
    return pick(row, "snapshot_id", "finished_at", "boot_id")


class Reply:
    def __init__(self, operation, target, limits, secret, arguments):
        self.limits = limits
        self.meta = {"target": target, "truncated": False}
        self.operation = operation
        self.partial = False
        self._values = []
        self._secret = secret
        self._request = [operation, {k: v for k, v in arguments.items() if k != "cursor"}]
        self.after = ()
        if "cursor" in arguments:
            token = arguments["cursor"]
            if not isinstance(token, dict) or set(token) != {"after", "tag"}:
                raise Rejected("invalid_cursor")
            if not isinstance(token["tag"], str) or not hmac.compare_digest(
                    token["tag"].encode(), self._tag(token["after"]).encode()):
                raise Rejected("invalid_cursor")
            self.after = tuple(token["after"])

    def _tag(self, after):
        return hmac.digest(self._secret, wire([self._request, after]), "sha256").hex()

    def reading(self, row, status):
        result = {"status": status}
        if status != "ok":
            self.partial = True
        if row is not None:
            result.update(observed_at=row["observed_at"], source=pick(row["source"], "reader", "unit"))
            if status == "ok":
                result["value"] = row["value"]
                self._values.append(result)
        return result

    def frame(self, frame):
        fields = {k: self.reading(event["observation"], event["status"]) for k, event in frame["fields"].items()}
        return dict(endpoint(frame), fields=fields)

    def _message(self, data):
        status = "partial" if self.partial or self.meta["truncated"] else "ok"
        return dict(status=status, operation=self.operation, data=data, meta=self.meta, error=None)

    def _fits(self, data):
        return len(wire(self._message(data))) <= self.limits.max_bytes

    def page(self, rows, key, project, **info):
        """Use one row of lookahead. The cursor describes the last item actually delivered."""
        items = []
        data = dict(info, items=items)
        last = None
        payload = 0
        for row in rows:
            position = key(row)
            if position <= self.after:
                continue
            if len(items) >= self.limits.max_records:
                break
            old_partial, old_count = self.partial, len(self._values)
            item = project(row)
            size = len(wire(item)) + int(bool(items))
            # Count each item once. Reserve space for a cursor if another page is needed.
            self.meta["next_cursor"] = {"after": list(position), "tag": self._tag(position)}
            self.meta["truncated"] = True
            envelope = len(wire(self._message(dict(info, items=[]))))
            if items and envelope + payload + size > self.limits.max_bytes:
                del self._values[old_count:]
                self.partial = old_partial
                break
            items.append(item)
            payload += size
            last = position
        else:
            self.meta["truncated"] = False
            self.meta.pop("next_cursor", None)
            return data
        self.meta.update(truncated=True, next_cursor={"after": list(last), "tag": self._tag(last)})
        return data

    def finish(self, data):
        if not self._fits(data):
            self.meta["truncated"] = True
            if "hits" in data:
                while data["hits"] and not self._fits(data):
                    data["hits"].pop()
            # Only remove values we projected. Never traverse or truncate arbitrary raw JSON.
            if self._values:
                excess = len(wire(self._message(data))) - self.limits.max_bytes
                sizes = [(len(wire(f["value"])), f) for f in self._values]
                for size, field in sorted(sizes, key=lambda pair: pair[0], reverse=True):
                    if excess <= 0:
                        break
                    saved = size + len(b'"value":') - len(b'"value_omitted":true')
                    if saved <= 0:
                        break
                    del field["value"]
                    field["value_omitted"] = True
                    excess -= saved
            if not self._fits(data):
                raise Rejected("response_too_large")
        return self._message(data)


def report_view(report):
    """Keep L4 statistics intact even when the interface can only deliver part of Top-K."""
    data = pick(report, "parameter_ids", "since", "until", "reference_snapshot_id", "reference_ids")
    data["target"] = pick(report["target"], "experiment", "host_id", "scope", "instance_id", "boot_id")
    data["stats"] = pick(report["stats"], "rounds", "field_statuses", "pair_statuses", "excluded",
                         "eligible", "returned", "has_more")
    data["hits"] = []
    for hit in report["hits"]:
        item = pick(hit, "kind", "parameter_id", "elapsed_seconds", "intervening_rounds", "gap_statuses")
        item["ranking"] = pick(hit["ranking"], "matched_ids", "comparable_ids", "coverage",
                               "finished_at", "snapshot_id")
        for name in (("frame",) if hit["kind"] == "state" else ("before", "after")):
            item[name] = endpoint(hit[name])
        data["hits"].append(item)
    return data
