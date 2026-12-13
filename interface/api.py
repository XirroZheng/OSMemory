"""One in-process interface per authorized target. Only call() accepts external requests."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from inspect import signature
from secrets import token_bytes

import collection
import model
from retrieval import Change, Query, search_report

from .access import Archive, archive_read, keys, require
from .output import Limits, Rejected, Reply, endpoint, failure, pick, report_view, wire


class MemoryInterface:
    def __init__(self, reader, *, experiment, host_id, scope, instance_id, parameter_ids, boot_id=None,
                 since=None, until=None, sources=(), selectors=None, collector=collection,
                 limits=Limits(), operations=None):
        """Bind a host-owned reader, field allowlist, live sources and optional historical interval."""
        model.check_ids(experiment, host_id, scope, instance_id)
        if boot_id is not None:
            model.check_ids(boot_id)
        self.target = dict(experiment=experiment, host_id=host_id, scope=scope, instance_id=instance_id,
                           boot_id=boot_id)
        self.allowed = frozenset(model.parameter_ids(parameter_ids))
        self.archive = Archive(reader, since, until)
        self.collector = collector
        self.sources = model.parameter_ids(sources, allow_empty=True)
        self.selectors = deepcopy(selectors or {})
        if set(self.sources) - set(collection.SOURCES) or set(self.selectors) - {
                "cgroup", "device", "data_path", "interface", "tid", "labels", "node_collectors"}:
            raise ValueError("unknown live source or selector")
        self.limits = limits
        self._secret = token_bytes(32)
        self.operations = frozenset(_OPERATIONS if operations is None else operations)
        if self.operations - _OPERATIONS.keys():
            raise ValueError("unknown operation")

    def call(self, request):
        """Return a JSON-compatible status, data, metadata and safe error code."""
        operation = None
        try:
            keys(request, {"operation", "arguments"})
            name = request.get("operation")
            require(isinstance(name, str) and name in _OPERATIONS)
            operation = name
            require(name in self.operations, "unavailable")
            arguments = request.get("arguments", {})
            require(isinstance(arguments, dict))
            wire(arguments)
            args = dict(arguments)
            target = dict(self.target)
            for key in target.keys() & args.keys():
                value = args.pop(key)
                model.check_ids(value)
                require(target[key] is None or target[key] == value, "unavailable")
                target[key] = value
            reply = Reply(name, target, self.limits, self._secret, arguments)
            action = _OPERATIONS[name]
            ctx = _Request(self, target, reply)
            signature(action).bind(ctx, **args)
            return reply.finish(action(ctx, **args))
        except Rejected as exc:
            return failure(operation, str(exc))
        except (TypeError, ValueError, KeyError, OverflowError, RecursionError):
            return failure(operation, "invalid_request")


class _Request:
    def __init__(self, session, target, reply):
        self.session, self.target, self.reply = session, target, reply
        self.archive = session.archive
        self.stream = pick(target, "experiment", "host_id", "scope", "instance_id")

    def fields(self, ids):
        require(isinstance(ids, (list, tuple)))
        ids = model.parameter_ids(ids)
        require(len(ids) <= self.session.limits.max_parameters, "limit_exceeded")
        require(self.session.allowed.issuperset(ids), "unavailable")
        return ids

    def live(self, action, ids):
        require(self.session.sources and ids, "unavailable")
        try:
            return action(*ids, sources=self.session.sources, **self.session.selectors)
        except (OSError, ValueError, RuntimeError):
            raise Rejected("collection_failed") from None

    def discover_parameters(self, prefix="", cursor=None):
        require(isinstance(prefix, str))
        require(self.session.sources, "unavailable")
        allowed = sorted(k for k in self.session.allowed if k.startswith(prefix))
        if not allowed:
            return {"items": [], "issue_count": 0}
        catalog = self.live(self.session.collector.discover, allowed)
        self.reply.partial = bool(catalog["issues"] or catalog["missing"])
        rows = ((k, entry) for k, entry in sorted(catalog["parameters"].items())
                if k in self.session.allowed and k.startswith(prefix) and entry["scope"] == self.target["scope"])
        return self.reply.page(rows, lambda r: (r[0],),
                               lambda r: dict(parameter_id=r[0], scope=r[1]["scope"],
                                              source=pick(r[1]["source"], "reader", "unit")),
                               issue_count=len(catalog["issues"]))

    def current(self, ids):
        context = self.live(self.session.collector.read, ids)
        observer = context["observer"]
        require(observer["host_id"] == self.target["host_id"]
                and self.target["boot_id"] in (None, observer["boot_id"]), "unavailable")
        require(context["selection"]["resolved_ids"] == {k: k for k in ids}, "unavailable")
        self.reply.meta["target"] = dict(self.target, boot_id=observer["boot_id"])
        rows = {r["parameter_id"]: r for r in context["records"] if r["parameter_id"] in ids
                and r["target"]["scope"] == self.target["scope"]
                and r["target"]["instance_id"] == self.target["instance_id"]}
        require(rows or context["skipped"], "unavailable")
        self.reply.partial = bool(context["issues"] or len(rows) != len(ids)
                                  or any(r["status"] != "ok" for r in rows.values()))
        return context, rows

    def observe(self, parameter_ids):
        ids = self.fields(parameter_ids)
        context, rows = self.current(ids)
        skipped = {s["parameter_id"]: s for s in context["skipped"] if s["scope"] == self.target["scope"]
                   and s.get("instance_id") in (None, self.target["instance_id"])}
        fields = {}
        for k in ids:
            status = rows[k]["status"] if k in rows else "unavailable"
            if k in skipped:
                status = "skipped" if "instance_id" in skipped[k] else "unbound"
            fields[k] = self.reply.reading(rows.get(k), status)
        return dict(started_at=context["started_at"], finished_at=context["finished_at"],
                    fields=fields, issue_count=len(context["issues"]))

    def page_window(self, since, until):
        window = self.archive.window(since, until)
        if self.reply.after:
            window["since"] = self.reply.after[0]
        return window

    def list_snapshots(self, since=None, until=None, cursor=None):
        window = self.page_window(since, until)
        with archive_read():
            rows = self.archive.reader.list_snapshots(experiment=self.target["experiment"], **window)
            visible = (r for r in rows if r["host_id"] == self.target["host_id"]
                       and self.target["boot_id"] in (None, r["boot_id"]))
            return self.reply.page(visible, _position, lambda r: dict(endpoint(r), status=r["status"]))

    def get_history(self, parameter_ids, since=None, until=None, cursor=None):
        ids = self.fields(parameter_ids)
        window = self.page_window(since, until)
        with archive_read(), closing(self.archive.iter_frames(ids, **self.target, **window)) as rows:
            return self.reply.page(rows, _position, self.reply.frame)

    def frame(self, snapshot_id, ids):
        model.check_ids(snapshot_id)
        with archive_read():
            return self.archive.get_frame(snapshot_id, ids, **self.target)

    def get_snapshot(self, snapshot_id, parameter_ids):
        return self.reply.frame(self.frame(snapshot_id, self.fields(parameter_ids)))

    def compare(self, before, after, parameter_ids):
        ids = self.fields(parameter_ids)
        left = self.frame(before, ids)
        right = left if before == after else self.frame(after, ids)
        results = {k: self.archive.compare_observations(left["fields"][k]["observation"],
                                                       right["fields"][k]["observation"]) for k in ids}
        self.reply.partial = any(v not in ("changed", "unchanged") for v in results.values())
        return dict(before=self.reply.frame(left), after=self.reply.frame(right), results=results)

    def get_context_at(self, parameter_ids, at, anchor_id=None):
        ids = self.fields(parameter_ids)
        require(self.archive.visible(at), "unavailable")
        if anchor_id is not None:
            model.check_ids(anchor_id)
        with archive_read():
            context = self.archive.reader.context_at(ids, **self.stream, at=at, anchor_id=anchor_id)
        anchor = context["anchor"]
        if anchor is not None:
            require(self.archive.visible(anchor["finished_at"])
                    and self.target["boot_id"] in (None, anchor["boot_id"]), "unavailable")
        fields = {}
        for k, field in context["fields"].items():
            item = pick(field, "coverage_at_anchor")
            if field["coverage_at_anchor"] != "ok":
                self.reply.partial = True
            for name in ("latest_attempt", "last_success", "latest_failure_since_success"):
                event = field[name]
                item[name] = None
                if event is None:
                    continue
                if not self.archive.visible(event["snapshot_finished_at"]):
                    self.reply.partial = True
                    continue
                evidence = self.reply.reading(event["observation"], event["status"])
                evidence.update(pick(event, "snapshot_id", "snapshot_finished_at", "age_seconds"))
                item[name] = evidence
            fields[k] = item
        return dict(at=context["at"], anchor=endpoint(anchor) if anchor else None, fields=fields)

    def retrieve(self, parameter_ids, since=None, until=None, reference=None, top_k=None, change=None,
                 required_ids=(), values=None, min_matches=0, min_coverage=0.0, allow_gaps=True,
                 max_gap_seconds=None):
        ids = self.fields(parameter_ids)
        window = self.archive.window(since, until)
        limit = min(self.session.limits.max_top_k, self.session.limits.max_records)
        top_k = min(limit, 5) if top_k is None else top_k
        require(type(top_k) is int and top_k > 0)
        require(top_k <= limit, "limit_exceeded")
        require(isinstance(required_ids, (tuple, list)) and type(min_matches) is int and min_matches >= 0)
        if change is not None:
            keys(change, {"parameter_id", "before_value", "after_value"})
            change = Change(**change)
        current = reference == {"kind": "current"}
        snapshot_id = None
        if reference is not None and not current:
            keys(reference, {"kind", "snapshot_id"})
            require(reference["kind"] == "snapshot")
            snapshot_id = reference["snapshot_id"]
            model.check_ids(snapshot_id)
        query = Query(**self.target, **window, parameter_ids=ids, top_k=top_k, change=change,
                      values={} if values is None else values, required_ids=required_ids,
                      min_matches=0 if current else min_matches, min_coverage=min_coverage,
                      allow_gaps=allow_gaps, max_gap_seconds=max_gap_seconds, reference_snapshot_id=snapshot_id)
        ids = self.fields(query.parameter_ids)
        if current:
            require("observe" in self.session.operations, "unavailable")
            context, rows = self.current(ids)
            self.reply.meta["reference"] = pick(context, "started_at", "finished_at")
            require(any(r["status"] == "ok" for r in rows.values()), "unavailable")
            query = replace(query, reference=context, min_matches=min_matches)
        with archive_read():
            report = search_report(self.archive, query)
        if (report["stats"]["field_statuses"].keys() - {"ok"}
                or reference is not None and len(report["reference_ids"]) < len(ids)):
            self.reply.partial = True
        return report_view(report)


def _position(row):
    return row["finished_at"], row["snapshot_id"]


_OPERATIONS = {
    "discover_parameters": _Request.discover_parameters,
    "observe": _Request.observe,
    "list_snapshots": _Request.list_snapshots,
    "get_snapshot": _Request.get_snapshot,
    "get_history": _Request.get_history,
    "get_context_at": _Request.get_context_at,
    "compare": _Request.compare,
    "retrieve": _Request.retrieve,
}
