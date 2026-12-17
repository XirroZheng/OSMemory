"""Model settings and tool continuations, without network access."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from .chat import ChatCompletions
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
