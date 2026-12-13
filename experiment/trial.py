"""One blinded, independent model question, with scoring against delivered evidence."""
from datetime import datetime, timedelta
import json

from client import ask
from interface import MemoryInterface, Tools
from interface.output import wire

HISTORY = ("list_snapshots", "get_snapshot", "get_history", "get_context_at", "compare")
OPERATIONS = {"A": (), "B": (), "C": HISTORY, "D": (*HISTORY, "retrieve"),
              "H": ("get_history",)}
LABELS = {"drop", "steady", "unknown"}


def _end(row):
    return (datetime.fromisoformat(row["finished_at"]) + timedelta(microseconds=1)).isoformat()


def _triple(case):
    i = case["center"]
    return case["rows"][i - 1:i + 2]


def question(case, group, max_bytes):
    rows, key = case["rows"], case["key"]
    window = _triple(case)
    text = (
        f"同一 cgroup 的 {key}，当前原始值为 {json.dumps(rows[-1]['value'])}。"
        f"可研究的时间范围是 [{rows[0]['finished_at']}, {_end(rows[-1])})。"
        f"请核对 [{window[0]['finished_at']}, {_end(window[-1])}) 内按完成时间排序的三个采样点。"
        "只判断这三个采样点，不推断采样间隔内的行为或性能因果。"
        "中间点数值下降且末点恢复首值为 drop，三点成功且值相同为 steady，"
        "任意一点缺测、失败或无法确认时为 unknown。CPU 配额的周期固定，比较第一项。"
        '只返回一个 JSON 对象，字段为 "label" 和 "evidence"。'
        "evidence 按时间列出三个点，每项仅含 snapshot_id、status、value，"
        "保留原始值类型，缺测或失败时 value 为 null。若没有历史访问能力，返回空数组。"
    )
    supplied = rows if group == "B" else []
    payload = wire(supplied) if supplied else b""
    if len(payload) > max_bytes:
        raise ValueError("raw B history exceeds the common budget; raise --bytes or reduce --rounds")
    if payload:
        text += "\n历史观测（含当前轮）\n" + payload.decode()
    return text, len(payload), supplied


class AuditedTools(Tools):
    """A reference alone (list/retrieve) never proves that a field was delivered."""
    def __init__(self, reader, case, group):
        self.key = case["key"]
        rows = case["rows"]
        super().__init__(MemoryInterface(
            reader, **case["target"], parameter_ids=[self.key], operations=OPERATIONS[group],
            since=rows[0]["finished_at"], until=_end(rows[-1])))
        self.batches = []

    def invoke(self, name, arguments):
        reply = super().invoke(name, arguments)
        batch = {}
        self.batches.append(batch)
        if reply["status"] == "error":
            return reply
        data = reply["data"]

        def remember(sid, field):
            if field["status"] != "ok" or "value" in field:
                batch[sid] = dict(status=field["status"], value=field.get("value"))

        if name == "get_context_at" and data["anchor"]:
            field = data["fields"][self.key]
            remember(data["anchor"]["snapshot_id"], {"status": field["coverage_at_anchor"]})
            for attr in ("latest_attempt", "last_success", "latest_failure_since_success"):
                if event := field[attr]:
                    remember(event["snapshot_id"], event)
        elif name in ("get_snapshot", "compare", "get_history"):
            frames = ([data] if name == "get_snapshot" else
                      [data["before"], data["after"]] if name == "compare" else data["items"])
            for frame in frames:
                remember(frame["snapshot_id"], frame["fields"][self.key])
        return reply


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate property")
    return result


def _evidence_format(items):
    return (isinstance(items, list) and len(items) in (0, 3)
            and all(isinstance(r, dict) and set(r) == {"snapshot_id", "status", "value"}
                    and isinstance(r["snapshot_id"], str) and bool(r["snapshot_id"])
                    and isinstance(r["status"], str)
                    and (isinstance(r["value"], str) if r["status"] == "ok" else r["value"] is None)
                    for r in items))


def grade(case, result, seen):
    answer = {}
    if result["stop_reason"] == "stop":
        try:
            answer = json.loads(result["answer"], object_pairs_hook=_unique)
        except (ValueError, TypeError, RecursionError):
            pass
    valid = (isinstance(answer, dict) and set(answer) == {"label", "evidence"}
             and isinstance(answer["label"], str) and answer["label"] in LABELS
             and _evidence_format(answer["evidence"]))
    predicted = answer["label"] if valid else None
    correct = predicted == case["label"]
    expected = [{k: row[k] for k in ("snapshot_id", "status", "value")} for row in _triple(case)]
    delivered = all(seen.get(row["snapshot_id"]) == {"status": row["status"], "value": row["value"]}
                    for row in expected)
    cited = valid and answer["evidence"] == expected
    return dict(valid=valid, predicted=predicted, correct=correct, delivered=delivered,
                cited=cited, grounded=correct and delivered and cited,
                unsupported=predicted in ("drop", "steady") and not (correct and delivered and cited))


def trial(client, reader, case, group, budget):
    text, supplied_bytes, supplied = question(case, group, budget.max_tool_bytes)
    tools = AuditedTools(reader, case, group) if OPERATIONS[group] else None
    result = ask(client, text, tools=tools, budget=budget)
    seen = {r["snapshot_id"]: dict(status=r["status"], value=r["value"]) for r in supplied}
    if tools:
        # An over-budget tool call or a call just before timeout may never reach the model.
        for batch, call in zip(tools.batches, result["tool_calls"], strict=True):
            if call["round"] < result["rounds"]:
                seen.update(batch)
    score = grade(case, result, seen)
    return dict(group=group, pair=case["pair"], stratum=case["stratum"], label=case["label"],
                case_id=case["target"]["experiment"], score=score, result=result,
                delivered_ids=sorted(seen), supplied_bytes=supplied_bytes)
