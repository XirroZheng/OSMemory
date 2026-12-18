"""Model settings and tool continuations, without network access."""

import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from .chat import ChatCompletions, ModelError, _stream_text
from .configure import _paths, _write
from .run import _turn


class ChatTests(TestCase):
    def request(self, path, effort=None):
        with patch("client.chat.HTTPSConnection") as https:
            response = https.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"status":"completed","output":[]}'
            client = ChatCompletions(
                url="https://example.org/v1/" + path,
                model="test",
                api_key="fixture",
                reasoning_effort=effort,
            )
            client.complete([{"role": "user", "content": "hello"}], [], timeout=1)
            return json.loads(https.return_value.request.call_args.kwargs["body"])

    def test_request_effort_by_protocol(self):
        chat = self.request("chat/completions", "high")
        self.assertEqual(chat["reasoning_effort"], "high")
        self.assertNotIn("reasoning", chat)
        responses = self.request("responses", "high")
        self.assertEqual(responses["reasoning"], {"effort": "high"})
        self.assertNotIn("reasoning_effort", responses)
        for path in ("chat/completions", "responses"):
            request = self.request(path)
            self.assertNotIn("reasoning_effort", request)
            self.assertNotIn("reasoning", request)

    def test_stream_keeps_only_final_text_and_usage(self):
        client = ChatCompletions(
            url="https://example.org/v1/chat/completions",
            model="m",
            api_key="fixture",
            reasoning_effort="high",
        )
        events = [
            {"model": "m-1", "choices": [{"delta": {"reasoning_content": "private"}}]},
            {"model": "m-1", "choices": [{"delta": {"content": "A"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 9}},
        ]
        data = (
            b": keepalive\n\n"
            + b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)
            + b"data: [DONE]\n"
        )
        with patch("client.chat.HTTPSConnection") as https:
            response = https.return_value.getresponse.return_value
            response.status = 200
            response.readline.side_effect = BytesIO(data).readline
            result = client.complete([], [], timeout=10, stream=True)
            sent = json.loads(https.return_value.request.call_args.kwargs["body"])
        self.assertTrue(sent["stream"] and sent["stream_options"]["include_usage"])
        self.assertEqual(sent["reasoning_effort"], "high")
        self.assertEqual(
            result["choices"], [{"message": {"content": "A"}, "finish_reason": "stop"}]
        )
        self.assertEqual(result["model"], "m-1")
        self.assertEqual(result["usage"], {"prompt_tokens": 9})

    def test_text_reply_checks_provider_shape_and_omits_reasoning(self):
        client = ChatCompletions(url="https://example.org/v1/chat/completions",
                                 model="m", api_key="fixture")
        message = {"content": "A", "reasoning_content": "private"}
        choice = {"message": message, "finish_reason": "stop"}
        reply = {"model": "m1", "choices": [choice]}
        with patch.object(client, "complete", return_value=reply) as complete:
            self.assertEqual(client.complete_text("hello", timeout=3),
                             {"model": "m1", "raw": "A", "finish": "stop", "usage": {}})
            for bad in (None, {}, dict(reply, choices=[]), dict(reply, choices=[choice, choice]),
                        dict(reply, usage=1), dict(reply, model=""),
                        dict(reply, choices=[dict(choice, message={"content": 123})])):
                complete.return_value = bad
                with self.assertRaisesRegex(ModelError, "invalid_response"):
                    client.complete_text("hello", timeout=3)

    def test_stream_rejects_truncation_or_invalid_events(self):
        first = b'data: {"model":"x","choices":[{"index":0,"delta":{"content":"A"}}]}\n'
        end = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n'
        done = b"data: [DONE]\n"
        for line in (
            b"",
            end,
            done,
            b'data: {"model":"y"}\n',
            b'data: {"error":{}}\n',
            b'data: {"choices":[{"index":1}]}\n',
            b'data: {"usage":42}\n',
            b"data: " + b"x" * 1048576,
        ):
            with self.assertRaises(ModelError):
                _stream_text(BytesIO(first + line))
        self.assertEqual(_stream_text(BytesIO(first + end + done))["usage"], {})

    def test_text_stream_cannot_accept_tools_or_responses(self):
        for path, tools in (("chat/completions", [{"name": "example"}]), ("responses", [])):
            client = ChatCompletions(
                url="https://example.org/v1/" + path, model="m", api_key="fixture"
            )
            with self.assertRaises(ValueError):
                client.complete([], tools, timeout=10, stream=True)

    def test_profile(self):
        home = self.enterContext(TemporaryDirectory())
        with patch.object(Path, "home", return_value=Path(home)):
            profile, secret = _paths("main", create=True)
            url = "https://example.org/v1/chat/completions"
            _write(profile, {"url": url, "model": "chosen", "reasoning_effort": "high"})
            _write(secret, {"url": url, "api_key": "fixture"})
            client = ChatCompletions.from_profile()
            self.assertEqual((client.model, client.reasoning_effort), ("chosen", "high"))
            _write(
                profile, {"url": "https://other.example.org/v1/chat/completions", "model": "other"}
            )
            with self.assertRaises(ValueError):
                ChatCompletions.from_profile()

    def test_continuation_field_only_on_tool_turn(self):
        message = {"role": "assistant", "reasoning_content": "fixture", "content": "done"}
        response = {"choices": [{"message": message}]}
        self.assertNotIn("reasoning_content", _turn(response, set())[0])
        message["tool_calls"] = [
            {"type": "function", "id": "t1", "function": {"name": "observe", "arguments": "{}"}}
        ]
        self.assertEqual(_turn(response, set())[0]["reasoning_content"], "fixture")
