"""Small, non-streaming Chat Completions and Responses transport. No global credentials or request logs."""
from http.client import HTTPConnection, HTTPSConnection, HTTPException
import json
import os
from urllib.parse import urlsplit

from . import responses


class ModelError(Exception):
    def __init__(self, code, status=None):
        super().__init__(code)
        self.status = status


class ChatCompletions:
    def __init__(self, *, url, model, api_key):
        """Use an exact endpoint. Do not forward authorization on redirects."""
        endpoint = urlsplit(url)
        local = endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
        if (not endpoint.hostname or endpoint.username is not None or endpoint.password is not None
                or endpoint.query or endpoint.fragment or not endpoint.path.startswith("/")
                or not (endpoint.scheme == "https" or (local and endpoint.scheme == "http"))):
            raise ValueError("expected a full HTTPS endpoint or a local loopback URL")
        if not model.strip() or not api_key.strip() or not api_key.isascii() or not api_key.isprintable():
            raise ValueError("invalid model or credentials")
        self._endpoint = endpoint
        self._key = api_key.strip()
        self.model = model.strip()

    @classmethod
    def from_env(cls):
        """The host chooses the model and destination. Never infer a provider from the key."""
        return cls(url=os.environ["OSMEMORY_API_URL"], model=os.environ["OSMEMORY_MODEL"],
                   api_key=os.environ["OSMEMORY_API_KEY"])

    @classmethod
    def from_profile(cls, name="main", *, model=None):
        """Load exactly one user profile, optionally overriding its model for this call."""
        from .configure import credentials
        url, default_model, key = credentials(name)
        return cls(url=url, model=default_model if model is None else model, api_key=key)

    def complete(self, messages, definitions, *, timeout):
        use_responses = self._endpoint.path.rstrip("/").endswith("/responses")
        request = {"model": self.model, "stream": False}
        if use_responses:
            request.update(responses.request_fields(messages, definitions))
        else:
            request["messages"] = messages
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
        except (ValueError, RecursionError):
            raise ModelError("invalid_response") from None
        finally:
            conn.close()
