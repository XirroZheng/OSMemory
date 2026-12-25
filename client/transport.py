"""Stateless JSON or event-stream POST. Never follow redirects or log provider payloads."""

import hashlib
import json
import os
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from .model import Model, ModelError

_MAX_DOCUMENT = 4 * 1024 * 1024
_MAX_STREAM = 32 * 1024 * 1024


def _document(data):
    if len(data) > _MAX_DOCUMENT:
        raise ModelError("model_response_too_large")
    try:
        doc = json.loads(data.decode())
    except (ValueError, RecursionError):
        raise ModelError("invalid_response") from None
    if not isinstance(doc, dict):
        raise ModelError("invalid_response")
    return doc


def _events(response):
    remaining = _MAX_STREAM
    data = bytearray()
    while True:
        line = response.readline(min(remaining, _MAX_DOCUMENT) + 1)
        if not line:
            raise ModelError("incomplete_stream")
        remaining -= len(line)
        if remaining < 0 or len(line) > _MAX_DOCUMENT:
            raise ModelError("model_response_too_large")
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            data.extend(line[5:].removeprefix(b" "))
            data.extend(b"\n")
            if len(data) > _MAX_DOCUMENT:
                raise ModelError("model_response_too_large")
        if line or not data:
            continue
        if data.strip() == b"[DONE]":
            return
        yield _document(data)
        data.clear()


def _stream(events, on_text):
    """Deltas are previews only. Require the full terminal Responses payload."""
    identity = {}
    for event in events:
        kind = event.get("type")
        if (
            not isinstance(kind, str)
            or kind in ("error", "response.failed")
            or event.get("error") is not None
        ):
            raise ModelError("invalid_response")
        if kind == "response.output_text.delta":
            if not isinstance(event.get("delta"), str):
                raise ModelError("invalid_response")
            if on_text is not None:
                on_text(event["delta"])
        if kind in ("response.created", "response.in_progress", "response.completed", "response.incomplete"):
            item = event.get("response")
            if not isinstance(item, dict):
                raise ModelError("invalid_response")
            for key in ("id", "model"):
                if key in item and identity.setdefault(key, item[key]) != item[key]:
                    raise ModelError("invalid_response")
            if kind in ("response.completed", "response.incomplete"):
                if item.get("status") != kind.removeprefix("response."):
                    raise ModelError("invalid_response")
                return item
    raise ModelError("incomplete_stream")


class Transport:
    def __init__(self, *, url, api_key, suffix="/responses"):
        if not isinstance(url, str) or not url.isprintable() or " " in url:
            raise ValueError("invalid endpoint")
        endpoint = urlsplit(url)
        local = endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not endpoint.hostname
            or endpoint.username is not None
            or endpoint.password is not None
            or endpoint.port == 0
            or "?" in url
            or "#" in url
            or suffix not in {"/responses", "/chat/completions"}
            or not endpoint.path.rstrip("/").endswith(suffix)
            or not (endpoint.scheme == "https" or (local and endpoint.scheme == "http"))
        ):
            raise ValueError("expected a full HTTPS model endpoint or a local loopback URL")
        if (
            not isinstance(api_key, str)
            or not api_key.strip()
            or not api_key.isascii()
            or not api_key.isprintable()
        ):
            raise ValueError("invalid credentials")
        self._endpoint = endpoint
        self._key = api_key.strip()

    def post(self, request, *, timeout, on_text=None, decode_stream=_stream):
        if type(request.get("stream")) is not bool:
            raise ValueError("stream must be a boolean")
        body = json.dumps(request, ensure_ascii=False, allow_nan=False).encode()
        endpoint = self._endpoint
        connection = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
        conn = connection(endpoint.hostname, endpoint.port, timeout=timeout)
        headers = {"Authorization": "Bearer " + self._key, "Content-Type": "application/json"}
        try:
            conn.request("POST", endpoint.path, body=body, headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                raise ModelError("http_error", response.status)
            if request["stream"]:
                return decode_stream(_events(response), on_text)
            return _document(response.read(_MAX_DOCUMENT + 1))
        except TimeoutError:
            raise ModelError("timeout") from None
        except (OSError, HTTPException):
            raise ModelError("network_error") from None
        finally:
            conn.close()


class RemoteModel(Model):
    """Common profile settings for independent requests."""

    suffix: str

    def __init__(self, *, url, model, api_key, reasoning_effort=None):
        if not isinstance(model, str) or not model.strip():
            raise ValueError("expected a model ID")
        if reasoning_effort is not None and (
            not isinstance(reasoning_effort, str) or not reasoning_effort.strip()
        ):
            raise ValueError("invalid reasoning effort")
        self._transport = Transport(url=url, api_key=api_key, suffix=self.suffix)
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
