"""Model contracts, endpoint adapters and the optional read-only L5 tool loop."""

from .chat import ChatCompletions
from .model import Model, ModelError, ToolCall, Turn
from .responses import Responses
from .run import Budget, ask

__all__ = [
    "Budget",
    "ChatCompletions",
    "Model",
    "ModelError",
    "Responses",
    "ToolCall",
    "Turn",
    "ask",
    "load_model",
]


def adapter(url):
    return ChatCompletions if url.rstrip("/").endswith("/chat/completions") else Responses


def load_model(name=None, *, model=None, reasoning_effort=None) -> Model:
    """Keep endpoint selection and credentials outside L5 and the experiment."""
    from .configure import credentials

    url, default, key, effort = credentials(name)
    return adapter(url)(
        url=url,
        model=default if model is None else model,
        api_key=key,
        reasoning_effort=effort if reasoning_effort is None else reasoning_effort,
    )
