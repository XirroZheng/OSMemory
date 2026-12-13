"""Map non-streaming Responses requests to the same read-only tool loop as Chat Completions."""


def request_fields(messages, definitions):
    # Each call is followed immediately by its result, including parallel calls.
    outputs = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
    items = []
    for message in messages:
        if message["role"] == "tool":
            continue
        if message.get("tool_calls"):
            for call in message["tool_calls"]:
                uid = call["id"]
                items.append(dict(type="function_call", call_id=uid, **call["function"]))
                items.append(dict(type="function_call_output", call_id=uid, output=outputs[uid]))
        else:
            items.append(message)
    fields = {"input": items, "store": False}
    if definitions:
        fields["tools"] = [dict(type="function", strict=False, **spec) for spec in definitions]
    return fields


def normalize(response):
    """The common loop checks IDs, argument types, tool permissions and termination."""
    if response.get("error") or response.get("status") not in ("completed", "incomplete"):
        raise ValueError("unsuccessful response")
    text, calls = [], []
    for item in response["output"]:
        if item["type"] == "function_call":
            calls.append({"type": "function", "id": item["call_id"],
                          "function": {"name": item["name"], "arguments": item["arguments"]}})
        elif item["type"] == "message" and item["role"] == "assistant":
            text.extend(part["text"] for part in item["content"] if part["type"] == "output_text")
    reason = "tool_calls" if calls else "stop"
    if response["status"] == "incomplete":
        detail = response.get("incomplete_details") or {}
        reason = "content_filter" if detail.get("reason") == "content_filter" else "length"
    usage = response.get("usage") or {}
    message = {"role": "assistant", "content": "".join(text) or None, "tool_calls": calls}
    return {"model": response.get("model"), "choices": [{"message": message, "finish_reason": reason}],
            "usage": {"prompt_tokens": usage.get("input_tokens"), "completion_tokens": usage.get("output_tokens"),
                      "total_tokens": usage.get("total_tokens")}}
