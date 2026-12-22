"""Exercise the Responses wire protocol without contacting a service."""

import json
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

from .model import ModelError
from .transport import Transport


def event(kind, **fields):
    return b"data: " + json.dumps({"type": kind, **fields}).encode() + b"\n\n"


class TransportTests(TestCase):
    def setUp(self):
        self.http = self.enterContext(patch("client.transport.HTTPSConnection"))
        self.conn = self.http.return_value
        self.client = Transport(url="https://example.org/api/v1/responses", api_key="fixture")

    def send(self, payload, *, stream=True, on_text=None, status=200):
        response = BytesIO(payload)
        response.status = status
        self.conn.getresponse.return_value = response
        return self.client.post({"stream": stream, "model": "test"}, timeout=3, on_text=on_text)

    def test_json_request(self):
        self.assertEqual(self.send(b'{"output":[]}', stream=False), {"output": []})
        self.http.assert_called_once_with("example.org", None, timeout=3)
        args, kwargs = self.conn.request.call_args
        self.assertEqual(args, ("POST", "/api/v1/responses"))
        self.assertEqual(json.loads(kwargs["body"]), {"stream": False, "model": "test"})
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer fixture")
        self.conn.close.assert_called_once()

    def test_stream_preserves_terminal_items_and_previews_only_output_text(self):
        output = [
            {"type": "reasoning", "encrypted_content": "opaque"},
            {"type": "function_call", "name": "read", "arguments": "{}", "call_id": "c1"},
        ]
        final = {"status": "completed", "model": "test", "output": output, "usage": {"input_tokens": 4}}
        data = (
            b": keep-alive\r\n\r\n"
            + event("response.created", response={"model": "test"})
            + event("response.reasoning_summary_text.delta", delta="private")
            + event("response.function_call_arguments.delta", delta="{")
            + event("response.output_text.delta", delta="读")
            + event("response.output_text.delta", delta="取")
            + b'event: response.completed\r\ndata:{"type":"response.completed",\r\ndata: "response":'
            + json.dumps(final).encode()
            + b"}\r\n\r\n"
        )
        preview = []
        self.assertEqual(self.send(data, on_text=preview.append), final)
        self.assertEqual(preview, ["读", "取"])

    def test_incomplete_status_is_preserved(self):
        result = {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}
        self.assertEqual(self.send(event("response.incomplete", response=result)), result)

    def test_bad_stream_never_returns_a_partial_answer(self):
        start = event("response.created", response={"id": "r1", "model": "m"})
        start += event("response.output_text.delta", delta="preview")
        for tail in (
            b"",
            b"data: [DONE]\n\n",
            b"data: {\n\n",
            b"data: []\n\n",
            event("error", message="private"),
            event("response.failed"),
            event("response.output_text.delta", delta=42),
            event("response.completed", response={"status": "incomplete"}),
            event("response.completed", response={"status": "completed", "model": "other"}),
            event("response.completed", response={"status": "completed", "id": "r2"}),
        ):
            with self.subTest(tail=tail), self.assertRaises(ModelError):
                self.send(start + tail)
        self.assertEqual(self.conn.close.call_count, self.conn.request.call_count)

    def test_bounded_input(self):
        with patch("client.transport._MAX_DOCUMENT", 32):
            for stream, data in ((False, b"x" * 33), (True, b"data:12345\n" * 7)):
                with self.assertRaisesRegex(ModelError, "model_response_too_large"):
                    self.send(data, stream=stream)
        with (
            patch("client.transport._MAX_STREAM", 20),
            self.assertRaisesRegex(ModelError, "model_response_too_large"),
        ):
            self.send(b":ping\n" * 4)

    def test_endpoint_and_safe_errors(self):
        for url in (
            "https://example.org/chat/completions",
            "https://example.org/responses?key=k",
            "https://example.org:invalid/v1/responses",
            "https://example.org/v1/responses#fragment",
            "https://user@example.org/responses",
            "http://example.org/responses",
        ):
            with self.assertRaises(ValueError):
                Transport(url=url, api_key="fixture")
        Transport(url="http://[::1]:9000/v1/responses", api_key="fixture")
        with self.assertRaisesRegex(ModelError, "^http_error$") as exc:
            self.send(b"private", status=302)
        self.assertEqual(exc.exception.status, 302)
        self.conn.request.assert_called_once()
        for error, code in ((TimeoutError(), "timeout"), (OSError("private"), "network_error")):
            self.conn.request.side_effect = error
            with self.assertRaisesRegex(ModelError, f"^{code}$"):
                self.send(b"")
