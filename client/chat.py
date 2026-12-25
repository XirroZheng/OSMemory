"""Stateless text-only Chat Completions for independent model decisions."""

from .model import EndpointModel, ModelError, Turn
from .transport import Transport, _events


def _stream(response, on_text):
    model = finish = usage = None
    parts = []
    for event in _events(response):
        if event.get("error") or not event.get("model") or model not in (None, event["model"]):
            raise ModelError("invalid_response")
        model = event["model"]
        usage = event.get("usage") or usage
        if not event["choices"]:
            continue
        (choice,) = event["choices"]
        delta = choice["delta"]
        if finish or delta.get("tool_calls") or delta.get("refusal"):
            raise ModelError("invalid_response")
        if text := delta.get("content"):
            parts.append(text)
            if on_text is not None:
                on_text(text)
        finish = choice.get("finish_reason")
    if not finish:
        raise ModelError("incomplete_stream")
    message = {"role": "assistant", "content": "".join(parts)}
    return {"model": model, "usage": usage, "choices": [{"message": message, "finish_reason": finish}]}


class ChatCompletions(EndpointModel):
    protocol = "chat_completions"

    def __init__(self, *, url, model, api_key, reasoning_effort=None):
        super().__init__(url=url, model=model, reasoning_effort=reasoning_effort)
        self._transport = Transport(
            url=url, api_key=api_key, path="/chat/completions", stream_reader=_stream
        )

    def turn(self, prompt, *, timeout, instructions=None, tools=(), history=(), stream=False, on_text=None):
        if tools or history:
            raise ValueError("Chat Completions supports independent text decisions only")
        if not isinstance(prompt, str) or not prompt.strip() or (on_text is not None and not stream):
            raise ValueError("invalid prompt or streaming options")
        messages = [{"role": "user", "content": prompt}]
        if instructions:
            messages.insert(0, {"role": "system", "content": instructions})
        request = {"model": self.model, "messages": messages, "stream": stream, "store": False}
        if stream:
            request["stream_options"] = {"include_usage": True}
        if self.reasoning_effort is not None:
            request["reasoning_effort"] = self.reasoning_effort
        try:
            result = self._transport.post(request, timeout=timeout, on_text=on_text)
            (choice,) = result["choices"]
            message = choice["message"]
            if (
                choice["finish_reason"] != "stop"
                or message["role"] != "assistant"
                or message.get("tool_calls")
                or message.get("refusal")
                or result.get("error")
                or not isinstance(message["content"], str)
                or not isinstance(result["model"], str)
            ):
                raise ModelError("invalid_response")
            counts = result.get("usage") or {}
            usage = {
                k: counts[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens") if k in counts
            }
            return Turn(result["model"], message["content"], usage=usage)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ModelError("invalid_response") from None
