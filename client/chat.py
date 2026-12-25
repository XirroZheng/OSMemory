"""Chat Completions adapter. A continuation belongs to one question only."""

from .model import EndpointModel, ModelError, ToolCall, Turn
from .transport import Transport, _events


def _stream(response, on_text):
    """Combine text and indexed function fragments before allowing a tool to run."""
    model = finish = usage = None
    parts, calls = [], {}
    for event in _events(response):
        if event.get("error") or not event.get("model") or model not in (None, event["model"]):
            raise ModelError("invalid_response")
        model = event["model"]
        usage = event.get("usage") or usage
        if not event["choices"]:
            continue
        (choice,) = event["choices"]
        delta = choice["delta"]
        if finish or delta.get("refusal"):
            raise ModelError("invalid_response")
        if text := delta.get("content"):
            parts.append(text)
            if on_text is not None:
                on_text(text)
        for fragment in delta.get("tool_calls") or ():
            i = fragment["index"]
            call = calls.setdefault(i, {"type": "function", "function": {"arguments": ""}})
            if fragment.get("id") and call.setdefault("id", fragment["id"]) != fragment["id"]:
                raise ModelError("invalid_response")
            fn = fragment.get("function") or {}
            if fn.get("name"):
                call["function"]["name"] = fn["name"]
            call["function"]["arguments"] += fn.get("arguments") or ""
        finish = choice.get("finish_reason")
    if not finish:
        raise ModelError("incomplete_stream")
    message = {"role": "assistant", "content": "".join(parts)}
    if calls:
        message["tool_calls"] = [calls[i] for i in range(len(calls))]
    return {"model": model, "usage": usage, "choices": [{"message": message, "finish_reason": finish}]}


def _parse(result):
    (choice,) = result["choices"]
    message = choice["message"]
    model = result["model"]
    if result.get("error") or message.get("refusal") or message["role"] != "assistant":
        raise ModelError("invalid_response")
    if not isinstance(model, str) or not model.strip():
        raise ModelError("invalid_response")
    calls = tuple(
        ToolCall(call["id"], call["function"]["name"], call["function"]["arguments"])
        for call in message.get("tool_calls") or ()
    )
    text = message.get("content") or ""
    if not isinstance(text, str) or choice["finish_reason"] != ("tool_calls" if calls else "stop"):
        raise ModelError("invalid_response")
    counts = result.get("usage") or {}
    usage = {k: counts[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens") if k in counts}
    if any(type(n) is not int or n < 0 for n in usage.values()):
        raise ModelError("invalid_response")
    return Turn(model, text, calls, usage, message if calls else None)


class ChatCompletions(EndpointModel):
    protocol = "chat_completions"

    def __init__(self, *, url, model, api_key, reasoning_effort=None):
        super().__init__(url=url, model=model, reasoning_effort=reasoning_effort)
        self._transport = Transport(
            url=url, api_key=api_key, path="/chat/completions", stream_reader=_stream
        )

    def turn(self, prompt, *, timeout, instructions=None, tools=(), history=(), stream=False, on_text=None):
        if not isinstance(prompt, str) or not prompt.strip() or (on_text is not None and not stream):
            raise ValueError("invalid prompt or streaming options")
        messages = [{"role": "user", "content": prompt}]
        if instructions:
            messages.insert(0, {"role": "system", "content": instructions})
        for previous, outputs in history:
            messages.append(previous.continuation)
            for call, output in zip(previous.calls, outputs, strict=True):
                messages.append({"role": "tool", "tool_call_id": call.id, "content": output})
        request = {"model": self.model, "messages": messages, "stream": stream, "store": False}
        if tools:
            request["tools"] = [{"type": "function", "function": spec} for spec in tools]
        if stream:
            request["stream_options"] = {"include_usage": True}
        if self.reasoning_effort is not None:
            request["reasoning_effort"] = self.reasoning_effort
        try:
            return _parse(self._transport.post(request, timeout=timeout, on_text=on_text))
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ModelError("invalid_response") from None
