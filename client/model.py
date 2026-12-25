"""Provider-independent model turns. History belongs to one caller, never to the model."""

import hashlib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


class ModelError(Exception):
    def __init__(self, code, status=None):
        super().__init__(code)
        self.status = status


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class Turn:
    model: str
    text: str
    calls: tuple[ToolCall, ...] = ()
    usage: dict = field(default_factory=dict)
    # Private to the adapter. The host returns it only within this question.
    continuation: object = field(default=None, repr=False)


class Model(ABC):
    @abstractmethod
    def turn(
        self, prompt, *, timeout, instructions=None, tools=(), history=(), stream=False, on_text=None
    ) -> Turn:
        """History contains (previous Turn, ordered tool outputs) pairs from this question."""

    def complete_text(self, prompt, *, timeout, instructions=None, stream=False, on_text=None):
        """A single independent decision without tools or prior turns."""
        turn = self.turn(prompt, timeout=timeout, instructions=instructions, stream=stream, on_text=on_text)
        if turn.calls or not turn.text.strip():
            raise ModelError("invalid_response")
        return {"model": turn.model, "raw": turn.text, "finish": "stop", "usage": turn.usage}


class EndpointModel(Model):
    def __init__(self, *, url, model, reasoning_effort):
        if not isinstance(model, str) or not model.strip():
            raise ValueError("expected a model ID")
        if reasoning_effort is not None and (
            not isinstance(reasoning_effort, str) or not reasoning_effort.strip()
        ):
            raise ValueError("invalid reasoning effort")
        self.model = model.strip()
        self.reasoning_effort = reasoning_effort
        self.endpoint_sha256 = hashlib.sha256(url.encode()).hexdigest()
