"""Small Chat Completions and Responses transport. No global credentials or request logs."""
import json
import os
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from . import responses


class ModelError(Exception):
    def __init__(self, code, status=None):
        super().__init__(code)
        self.status = status


def _stream_text(response):
    """Collect one plain-text Chat Completion. Ignore reasoning deltas."""
    parts, model, finish, usage = [], None, None, {}
    remaining = 32 * 1024 * 1024
    while True:
        line = response.readline(min(remaining, 1024 * 1024) + 1)
        if not line:
            raise ModelError("incomplete_stream")
        remaining -= len(line)
        if remaining < 0 or len(line) > 1024 * 1024:
            raise ModelError("model_response_too_large")
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            if not model or finish is None:
                raise ModelError("incomplete_stream")
            choice = {"message": {"content": "".join(parts)}, "finish_reason": finish}
            return {"model": model, "choices": [choice], "usage": usage}
        event = json.loads(data)
        if not isinstance(event, dict) or "error" in event:
            raise ModelError("invalid_response")
        if name := event.get("model"):
            if not isinstance(name, str) or model not in (None, name):
                raise ModelError("invalid_response")
            model = name
        if event.get("usage") is not None:
            usage = event["usage"]
            if not isinstance(usage, dict):
                raise ModelError("invalid_response")
        choices = event.get("choices", [])
        if not isinstance(choices, list) or len(choices) > 1:
            raise ModelError("invalid_response")
        if not choices:
            continue
        item = choices[0]
        if not isinstance(item, dict) or item.get("index", 0) != 0:
            raise ModelError("invalid_response")
        delta = item.get("delta", {})
        if not isinstance(delta, dict) or delta.get("tool_calls"):
            raise ModelError("invalid_response")
        content = delta.get("content")
        if content is not None:
            if not isinstance(content, str) or (finish is not None and content):
                raise ModelError("invalid_response")
            parts.append(content)
        if reason := item.get("finish_reason"):
            if not isinstance(reason, str) or finish not in (None, reason):
                raise ModelError("invalid_response")
            finish = reason


class ChatCompletions:
    def __init__(self, *, url, model, api_key, reasoning_effort=None):
        """Use an exact endpoint. Do not forward authorization on redirects."""
        endpoint = urlsplit(url)
        local = endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
        if (not endpoint.hostname or endpoint.username is not None or endpoint.password is not None
                or endpoint.query or endpoint.fragment or not endpoint.path.startswith("/")
                or not (endpoint.scheme == "https" or (local and endpoint.scheme == "http"))):
            raise ValueError("expected a full HTTPS endpoint or a local loopback URL")
        if not model.strip() or not api_key.strip() or not api_key.isascii() or not api_key.isprintable():
            raise ValueError("invalid model or credentials")
        if reasoning_effort is not None and (not isinstance(reasoning_effort, str) or not reasoning_effort.strip()):
            raise ValueError("invalid reasoning effort")
        self.reasoning_effort = reasoning_effort
        self._endpoint = endpoint
        self._key = api_key.strip()
        self.model = model.strip()

    @classmethod
    def from_env(cls):
        """The host chooses the model and destination. Never infer a provider from the key."""
        return cls(url=os.environ["OSMEMORY_API_URL"], model=os.environ["OSMEMORY_MODEL"],
                   api_key=os.environ["OSMEMORY_API_KEY"],
                   reasoning_effort=os.environ.get("OSMEMORY_REASONING_EFFORT"))

    @classmethod
    def from_profile(cls, name="main", *, model=None):
        """Load exactly one user profile, optionally overriding its model for this call."""
        from .configure import credentials
        url, default_model, key, effort = credentials(name)
        return cls(url=url, model=default_model if model is None else model,
                   api_key=key, reasoning_effort=effort)

    def complete_text(self, prompt, *, timeout, stream=False):
        """Return a single text reply without provider-specific fields or reasoning."""
        reply = self.complete([{"role": "user", "content": prompt}], [], timeout=timeout, stream=stream)
        try:
            [choice] = reply["choices"]
            name = reply["model"]
            finish = choice["finish_reason"]
            message = choice["message"]
            content = message["content"]
            usage = reply.get("usage")
            if (not isinstance(name, str) or not name.strip()
                    or not isinstance(finish, str) or not finish
                    or message.get("tool_calls")
                    or (content is not None and not isinstance(content, str))
                    or (usage is not None and not isinstance(usage, dict))):
                raise ModelError("invalid_response")
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ModelError("invalid_response") from None
        return {"model": name, "raw": content or "", "finish": finish, "usage": usage or {}}

    def complete(self, messages, definitions, *, timeout, stream=False):
        use_responses = self._endpoint.path.rstrip("/").endswith("/responses")
        if stream and (use_responses or definitions):
            raise ValueError("streaming requires a text-only Chat Completions request")
        request = {"model": self.model, "stream": stream}
        if stream:
            request["stream_options"] = {"include_usage": True}
        if use_responses:
            request.update(responses.request_fields(messages, definitions))
            if self.reasoning_effort is not None:
                request["reasoning"] = {"effort": self.reasoning_effort}
        else:
            request["messages"] = messages
            if self.reasoning_effort is not None:
                request["reasoning_effort"] = self.reasoning_effort
            if definitions:
                request["tools"] = [{"type": "function", "function": spec} for spec in definitions]
        body = json.dumps(request, ensure_ascii=False, allow_nan=False).encode()
        endpoint = self._endpoint
        connection = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
        conn = connection(endpoint.hostname, endpoint.port, timeout=timeout)
        try:
            conn.request("POST", endpoint.path, body=body,
                         headers={"Authorization": "Bearer " + self._key, "Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise ModelError("http_error", response.status)
            if stream:
                return _stream_text(response)
            max_size = 2 * 1024 * 1024
            payload = response.read(max_size + 1)
            if len(payload) > max_size:
                raise ModelError("model_response_too_large")
            data = json.loads(payload)
            return responses.normalize(data) if use_responses else data
        except TimeoutError:
            raise ModelError("timeout") from None
        except (OSError, HTTPException):
            raise ModelError("network_error") from None
        except (KeyError, TypeError, AttributeError, ValueError, RecursionError):
            raise ModelError("invalid_response") from None
        finally:
            conn.close()
