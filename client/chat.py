"""Chat Completions for independent text decisions. No tool or session state."""

from .model import ModelError, Turn
from .transport import RemoteModel


def _content(message):
    if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
        raise ModelError("invalid_response")
    if message.get("refusal"):
        raise ModelError("refusal")
    if message.get("tool_calls") or message.get("function_call"):
        raise ModelError("tools_disabled")
    text = message.get("content")
    if text is not None and not isinstance(text, str):
        raise ModelError("invalid_response")
    return text or ""


def _parse(events, on_text=None, *, stream=True):
    identity, usage, parts = {}, {}, []
    finished = False
    for event in events:
        if event.get("error") is not None:
            raise ModelError("invalid_response")
        for name in ("id", "model"):
            if name in event and identity.setdefault(name, event[name]) != event[name]:
                raise ModelError("invalid_response")
        raw = event.get("usage")
        if raw is not None:
            if not isinstance(raw, dict):
                raise ModelError("invalid_response")
            for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
                if name in raw:
                    if type(raw[name]) is not int or raw[name] < 0:
                        raise ModelError("invalid_response")
                    usage[name] = raw[name]
        choices = event.get("choices")
        if stream and choices == [] and raw is not None:
            continue
        if finished or not isinstance(choices, list) or len(choices) != 1:
            raise ModelError("invalid_response")
        choice = choices[0]
        if not isinstance(choice, dict) or choice.get("index", 0) != 0:
            raise ModelError("invalid_response")
        text = _content(choice.get("delta" if stream else "message"))
        if text:
            parts.append(text)
            if on_text is not None:
                on_text(text)
        reason = choice.get("finish_reason")
        if reason is not None:
            if reason != "stop":
                raise ModelError(reason if reason in ("length", "content_filter") else "invalid_response")
            finished = True
    if not finished:
        raise ModelError("incomplete_stream" if stream else "invalid_response")
    model = identity.get("model")
    if not isinstance(model, str) or not model.strip() or not parts:
        raise ModelError("invalid_response")
    return Turn(model, "".join(parts), usage=usage)


class ChatCompletions(RemoteModel):
    protocol = "chat_completions"
    suffix = "/chat/completions"

    def turn(
        self, prompt, *, timeout, instructions=None, tools=(), history=(), stream=False, on_text=None
    ):
        if tools or history:
            raise ModelError("tools_disabled")
        if not isinstance(prompt, str) or not prompt.strip() or (on_text is not None and not stream):
            raise ValueError("expected a prompt and streaming for text previews")
        messages = []
        if instructions:
            messages.append({"role": "system", "content": instructions})
        messages.append({"role": "user", "content": prompt})
        request = {"model": self.model, "messages": messages, "store": False, "stream": stream}
        if stream:
            request["stream_options"] = {"include_usage": True}
        if self.reasoning_effort is not None:
            request["reasoning_effort"] = self.reasoning_effort
        response = self._transport.post(request, timeout=timeout, on_text=on_text, decode_stream=_parse)
        return response if stream else _parse([response], stream=False)
