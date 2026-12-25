"""No network access. Exercise Chat Completions through the public model API."""

import json
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

from . import ChatCompletions, ModelError, Responses, load_model

URL = "https://example.org/v1/chat/completions"


def chunk(text, reason=None, model="m"):
    return {
        "model": model,
        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": reason}],
    }


def stream(*events):
    return b"".join(b"data: " + json.dumps(item).encode() + b"\r\n\r\n" for item in events)


DONE = b"data: [DONE]\n\n"


class ChatTests(TestCase):
    def setUp(self):
        self.conn = self.enterContext(patch("client.transport.HTTPSConnection")).return_value
        with patch("client.configure.credentials", return_value=(URL, "m", "fixture", None)):
            self.client = load_model("pilot")
        self.assertIsInstance(self.client, ChatCompletions)

    def send(self, data, **kwargs):
        response = BytesIO(data)
        response.status = 200
        self.conn.getresponse.return_value = response
        return self.client.complete_text("question", timeout=3, **kwargs)

    def test_text_chunks_and_final_usage(self):
        end = {"choices": [], "usage": {"total_tokens": 22, "other": "private"}}
        preview = []
        result = self.send(
            stream(chunk("A"), chunk("01", "stop"), end) + DONE,
            instructions="pick",
            stream=True,
            on_text=preview.append,
        )
        self.assertEqual(preview, ["A", "01"])
        self.assertEqual(
            result, {"raw": "A01", "model": "m", "finish": "stop", "usage": {"total_tokens": 22}}
        )
        args, kwargs = self.conn.request.call_args
        self.assertEqual(args, ("POST", "/v1/chat/completions"))
        body = json.loads(kwargs["body"])
        self.assertFalse(body["store"])
        self.assertEqual(
            body["messages"],
            [
                {"role": "system", "content": "pick"},
                {"role": "user", "content": "question"},
            ],
        )
        self.assertNotIn("reasoning_effort", body)

    def test_incomplete_mixed_and_ambiguous_streams_fail(self):
        start = stream(chunk("A"))
        for tail in (
            DONE,
            stream(chunk("01", "stop")),
            stream(chunk("01", "length")) + DONE,
            stream(chunk("01", "stop", "other")) + DONE,
            stream(chunk("01", "stop"), chunk("02")) + DONE,
            stream({"choices": []}) + DONE,
            stream({"choices": [{"delta": {"tool_calls": [{}]}, "finish_reason": "stop"}]}) + DONE,
            stream({"error": {"message": "private"}}) + DONE,
        ):
            with self.subTest(tail=tail), self.assertRaises(ModelError):
                self.send(start + tail, stream=True)

    def test_independent_json_and_explicit_protocol(self):
        message = {"role": "assistant", "content": "OK"}
        data = {"model": "m", "choices": [{"message": message, "finish_reason": "stop"}]}
        self.assertEqual(self.send(json.dumps(data).encode())["raw"], "OK")
        with self.assertRaises(ValueError):
            Responses(url=URL, api_key="fixture", model="m")
        with self.assertRaisesRegex(ModelError, "tools_disabled"):
            self.client.turn("q", tools=[{}], timeout=2)
        self.conn.request.assert_called_once()
