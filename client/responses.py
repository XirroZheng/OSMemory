"""Stateless Responses adapter. Only the caller of turn owns tool continuations."""

import hashlib
import os

from .model import Model, ModelError, ToolCall, Turn
from .transport import Transport


def _parse(response):
    if response.get("error"):
        raise ModelError("invalid_response")
    if response.get("status") == "incomplete":
        reason = (response.get("incomplete_details") or {}).get("reason")
        raise ModelError("content_filter" if reason == "content_filter" else "length")
    model, items = response["model"], response["output"]
    if (
        response["status"] != "completed"
        or not isinstance(model, str)
        or not model.strip()
        or not isinstance(items, list)
    ):
        raise ModelError("invalid_response")

    text, calls = [], []
    for item in items:
        kind = item["type"]
        if kind == "reasoning":
            continue
        if item.get("status", "completed") != "completed":
            raise ModelError("invalid_response")
        if kind == "function_call":
            calls.append(ToolCall(item["call_id"], item["name"], item["arguments"]))
        elif kind == "message" and item["role"] == "assistant" and isinstance(item["content"], list):
            for part in item["content"]:
                if part["type"] == "refusal":
                    raise ModelError("refusal")
                if part["type"] != "output_text" or not isinstance(part["text"], str):
                    raise ModelError("invalid_response")
                text.append(part["text"])
        else:
            raise ModelError("invalid_response")
    raw = response.get("usage")
    usage = {}
    if raw is not None:
        if not isinstance(raw, dict):
            raise ModelError("invalid_response")
        for source, dest in (
            ("input_tokens", "prompt_tokens"),
            ("output_tokens", "completion_tokens"),
            ("total_tokens", "total_tokens"),
        ):
            value = raw.get(source)
            if value is not None:
                if type(value) is not int or value < 0:
                    raise ModelError("invalid_response")
                usage[dest] = value
    return Turn(model, "".join(text), tuple(calls), usage, tuple(items) if calls else None)


class Responses(Model):
    protocol = "responses"

    def __init__(self, *, url, model, api_key, reasoning_effort=None):
        if not isinstance(model, str) or not model.strip():
            raise ValueError("expected a model ID")
        if reasoning_effort is not None and (
            not isinstance(reasoning_effort, str) or not reasoning_effort.strip()
        ):
            raise ValueError("invalid reasoning effort")
        self._transport = Transport(url=url, api_key=api_key)
        self.model = model.strip()
        self.reasoning_effort = reasoning_effort
        self.endpoint_sha256 = hashlib.sha256(url.encode()).hexdigest()

    @classmethod
    def from_env(cls):
        return cls(
            url=os.environ["OSMEMORY_API_URL"],
            model=os.environ["OSMEMORY_MODEL"],
            api_key=os.environ["OSMEMORY_API_KEY"],
            reasoning_effort=os.environ.get("OSMEMORY_REASONING_EFFORT"),
        )

    def turn(
        self, prompt, *, timeout, instructions=None, tools=(), history=(), stream=False, on_text=None
    ):
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("expected a nonempty prompt")
        if on_text is not None and not stream:
            raise ValueError("text previews require streaming")
        items = [{"role": "user", "content": prompt}]
        for previous, outputs in history:
            items.extend(previous.continuation)
            for call, output in zip(previous.calls, outputs, strict=True):
                items.append({"type": "function_call_output", "call_id": call.id, "output": output})
        request = {"model": self.model, "input": items, "store": False, "stream": stream}
        if instructions:
            request["instructions"] = instructions
        if tools:
            request["tools"] = [{**spec, "type": "function", "strict": False} for spec in tools]
            request["include"] = ["reasoning.encrypted_content"]
        if self.reasoning_effort is not None:
            request["reasoning"] = {"effort": self.reasoning_effort}
        response = self._transport.post(request, timeout=timeout, on_text=on_text)
        try:
            return _parse(response)
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            raise ModelError("invalid_response") from None
