"""Model substitution, isolated tool turns and credential binding. No network requests."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock, patch

from interface import Limits, Tools

from . import Budget, Model, ModelError, Responses, ToolCall, Turn, ask, load_model
from .configure import _paths, _write, credentials, main

URL = "https://example.org/v1/responses"


def response(*items, model="fixture"):
    return {
        "model": model,
        "status": "completed",
        "output": list(items),
        "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
    }


def message(text):
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


def call(uid, name="list_snapshots"):
    return {"type": "function_call", "call_id": uid, "name": name, "arguments": "{}"}


def session():
    api = Mock(allowed={"cpu"}, operations={"list_snapshots"}, sources=(), limits=Limits())
    api.call.side_effect = lambda _: {
        "operation": "list_snapshots",
        "data": {"items": [{"snapshot_id": "local"}]},
        "meta": {"target": {"scope": "host", "boot_id": "private"}},
        "status": "ok",
        "error": None,
    }
    return api


class ModelTests(TestCase):
    def setUp(self):
        self.client = Responses(url=URL, model="fixture", api_key="fixture", reasoning_effort="low")
        self.post = self.enterContext(patch("client.transport.Transport.post"))
        self.api = session()
        self.tools = Tools(self.api)

    def test_adapter_independent_tool_loop(self):
        class Custom(Model):
            def turn(self, prompt, *, timeout, history=(), **options):
                if not history:
                    return Turn("local", "", (ToolCall("id", "list_snapshots", "{}"),))
                outputs = history[-1][1]
                return Turn("local", json.loads(outputs[0])["data"]["items"][0]["snapshot_id"])

        self.assertEqual(ask(Custom(), "question", tools=self.tools)["answer"], "local")
        self.post.assert_not_called()

    def test_configuration_never_forwards_a_key_to_a_different_endpoint(self):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(home)))
        self.enterContext(patch("builtins.print"))
        with (
            patch("sys.argv", ["configure", "--model", "a", "--url", URL]),
            patch("client.configure.getpass", return_value="fixture"),
        ):
            main()
        with patch("sys.argv", ["configure", "--model", "b", "--reasoning-effort", "low"]):
            main()
        self.assertEqual(credentials("main"), (URL, "b", "fixture", "low"))
        with (
            patch("sys.argv", ["configure", "--url", "https://other.example.org/v1/responses"]),
            patch("builtins.input", return_value="N"),
        ):
            main()
        self.assertEqual(credentials("main"), (URL, "b", "fixture", "low"))
        self.post.assert_not_called()

    def test_local_default_and_explicit_profile(self):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(home)))
        for name in ("main", "second"):
            profile, secret = _paths(name, create=True)
            _write(profile, {"url": URL, "model": name})
            _write(secret, {"url": URL, "api_key": "fixture"})
        default = profile.parent / "default"
        _write(default, {"profile": "second"})
        self.assertEqual(load_model().model, "second")
        with patch("sys.argv", ["configure", "--model", "updated"]), patch("builtins.print"):
            main()
        self.assertEqual(load_model("second").model, "updated")
        self.assertEqual(load_model("main").model, "main")
        _write(default, {"profile": "missing"})
        with self.assertRaises(FileNotFoundError):
            load_model()
        _write(default, {"profile": "../main"})
        with self.assertRaises(ValueError):
            load_model()
        self.assertEqual(load_model("main").model, "main")
        self.post.assert_not_called()

    def test_profile_and_bound_endpoint(self):
        home = self.enterContext(TemporaryDirectory())
        with patch.object(Path, "home", return_value=Path(home)):
            profile, secret = _paths("main", create=True)
            _write(profile, {"url": URL, "model": "chosen", "reasoning_effort": "high"})
            _write(secret, {"url": URL, "api_key": "fixture"})
            client = load_model()
            self.assertEqual((client.model, client.reasoning_effort), ("chosen", "high"))
            other = load_model(model="another", reasoning_effort="low")
            self.assertEqual((other.model, other.reasoning_effort), ("another", "low"))
            self.assertEqual(client.endpoint_sha256, other.endpoint_sha256)
            _write(profile, {"url": "https://other.example.org/v1/responses", "model": "other"})
            with self.assertRaises(ValueError):
                load_model()

    def test_full_continuation_only_inside_one_question(self):
        reason = {"type": "reasoning", "id": "r", "encrypted_content": "opaque", "summary": []}
        first = [reason, message("checking"), call("a"), call("b")]
        self.post.side_effect = [
            response(*first),
            response(call("c")),
            response(message("done")),
            response(message("independent")),
        ]
        preview = []
        result = ask(self.client, "first", tools=self.tools, stream=True, on_text=preview.append)
        self.assertEqual((result["rounds"], result["answer"], self.api.call.call_count), (3, "done", 3))
        self.assertEqual(result["usage"], {"prompt_tokens": 30, "completion_tokens": 6, "total_tokens": 36})
        self.assertNotIn("opaque", str(result))
        self.assertNotIn("private", str(result))
        self.assertEqual(self.client.complete_text("other", timeout=1)["raw"], "independent")
        a, b, c, d = [x.args[0] for x in self.post.call_args_list]
        for request in (a, b, c, d):
            self.assertFalse(request["store"])
            self.assertFalse({"conversation", "previous_response_id"} & request.keys())
            self.assertEqual(request["reasoning"], {"effort": "low"})
        self.assertEqual(a["include"], ["reasoning.encrypted_content"])
        self.assertEqual(a["tools"][0]["type"], "function")
        self.assertEqual(b["input"][1:5], first)
        self.assertEqual([item["call_id"] for item in b["input"][-2:]], ["a", "b"])
        self.assertEqual(c["input"][:-2], b["input"])
        self.assertEqual(c["input"][-1]["call_id"], "c")
        self.assertEqual(d["input"], [{"role": "user", "content": "other"}])
        self.assertNotIn("tools", d)

    def test_concurrent_questions_keep_separate_histories_and_boot_aliases(self):
        barrier = Barrier(2, timeout=5)

        def post(request, **kwargs):
            items = request["input"]
            marker = items[0]["content"]
            barrier.wait()
            if len(items) == 1:
                return response({"type": "reasoning", "encrypted_content": marker}, call("shared-id"))
            self.assertEqual(items[1]["encrypted_content"], marker)
            self.assertEqual(json.loads(items[-1]["output"])["meta"]["target"]["boot_id"], "boot-1")
            return response(message(marker))

        self.tools._boots["other"] = "boot-1"
        self.post.side_effect = post
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda q: ask(self.client, q, tools=self.tools), ("A", "B")))
        self.assertEqual([r["answer"] for r in results], ["A", "B"])
        self.assertEqual(self.tools._boots, {"other": "boot-1"})

    def test_forbidden_and_malformed_batches_execute_nothing(self):
        for second in (call("a"), call("b", "unlisted"), dict(call("b"), arguments=None)):
            self.post.return_value = response(call("a"), second)
            self.assertEqual(ask(self.client, "q", tools=self.tools)["stop_reason"], "invalid_response")
        self.post.return_value = response(call("a"))
        self.assertEqual(ask(self.client, "q")["stop_reason"], "tools_disabled")
        self.assertEqual(
            ask(self.client, "q", tools=self.tools, budget=Budget(max_rounds=1))["stop_reason"],
            "round_limit",
        )
        self.assertEqual(
            ask(self.client, "q", tools=self.tools, expected_model="other")["stop_reason"],
            "unverified_model",
        )
        self.api.call.assert_not_called()

    def test_never_execute_duplicate_ids_or_changed_model(self):
        for reply, expected in (
            (response(call("a")), "invalid_response"),
            (response(call("b"), model="other"), "unverified_model"),
        ):
            self.api.call.reset_mock()
            self.post.side_effect = [response(call("a")), reply]
            self.assertEqual(ask(self.client, "q", tools=self.tools)["stop_reason"], expected)
            self.api.call.assert_called_once()

    def test_no_partial_or_unsafe_text(self):
        for bad in (
            None,
            {},
            response(),
            response(call("a")),
            response(message(1)),
            response(message("x"), model=""),
            response({"type": "web_search_call"}),
            dict(response(message("x")), usage={"input_tokens": False}),
            dict(response(message("x")), status="incomplete"),
        ):
            self.post.return_value = bad
            with self.subTest(bad=bad), self.assertRaises(ModelError):
                self.client.complete_text("q", timeout=1)
        self.post.return_value = dict(response(call("a")), status="incomplete")
        self.assertEqual(ask(self.client, "q", tools=self.tools)["stop_reason"], "length")
        self.api.call.assert_not_called()

    def test_budget_and_http_failures(self):
        self.post.return_value = response(call("a"), call("b"))
        for budget, reason in (
            (Budget(max_calls=1), "call_limit"),
            (Budget(max_tool_bytes=1), "byte_limit"),
        ):
            self.assertEqual(ask(self.client, "q", tools=self.tools, budget=budget)["stop_reason"], reason)
        self.api.call.assert_called_once()
        self.post.side_effect = ModelError("http_error", 503)
        out = ask(self.client, "q")
        self.assertEqual((out["stop_reason"], out["http_status"]), ("http_error", 503))
        self.assertIsNone(out["usage"]["total_tokens"])


class ChatTests(TestCase):
    def setUp(self):
        endpoint = "https://fixture.invalid/v1/chat/completions"
        with patch("client.configure.credentials", return_value=(endpoint, "m", "test", None)):
            self.client = load_model("any")
        self.assertEqual(self.client.protocol, "chat_completions")

    def test_chat_decisions_share_no_history_or_internal_reasoning(self):
        message = {"role": "assistant", "content": "A01", "reasoning_content": "private"}
        choice = {"message": message, "finish_reason": "stop"}
        result = {"model": "m", "choices": [choice], "usage": {"total_tokens": 5}}
        with patch("client.transport.Transport.post", return_value=result) as post:
            for prompt in ("first", "second"):
                reply = self.client.complete_text(prompt, timeout=10, instructions="choose")
                self.assertEqual(
                    reply, {"raw": "A01", "model": "m", "finish": "stop", "usage": {"total_tokens": 5}}
                )
                request = post.call_args.args[0]
                self.assertFalse(request["store"])
                self.assertEqual([x["content"] for x in request["messages"]], ["choose", prompt])
                self.assertNotIn("tools", request)
            choice["finish_reason"] = "length"
            with self.assertRaises(ModelError):
                self.client.complete_text("q", timeout=1)

    def test_chat_nonstream_tool_continuation_is_question_local(self):
        tool = {"id": "abc", "type": "function", "function": {"name": "list_snapshots", "arguments": "{}"}}
        first = {"role": "assistant", "content": None, "tool_calls": [tool]}
        last = {"role": "assistant", "content": "ok"}
        replies = [
            {"model": "m", "choices": [{"message": msg, "finish_reason": reason}]}
            for msg, reason in ((first, "tool_calls"), (last, "stop"))
        ]
        with patch("client.transport.Transport.post", side_effect=replies) as post:
            result = ask(self.client, "question", tools=Tools(session()))
            self.assertEqual(result["answer"], "ok")
            messages = post.call_args.args[0]["messages"]
            self.assertEqual(messages[-2], first)
            self.assertEqual(messages[-1]["tool_call_id"], "abc")

    def test_chat_stream_needs_explicit_end_and_stable_model(self):
        from io import BytesIO

        def chunk(model, choices, usage=None):
            return (
                b"data: "
                + json.dumps({"model": model, "choices": choices, "usage": usage}).encode()
                + b"\n\n"
            )

        a = chunk("m", [{"delta": {"content": "A01"}}])
        b = chunk("m", [{"delta": {}, "finish_reason": "stop"}])
        end = chunk("m", [], {"total_tokens": 7}) + b"data: [DONE]\n\n"
        with patch("client.transport.HTTPSConnection") as http:

            def send(data):
                response = BytesIO(data)
                response.status = 200
                http.return_value.getresponse.return_value = response
                return self.client.complete_text("q", timeout=3, stream=True)

            reply = send(a + b + end)
            self.assertEqual((reply["raw"], reply["usage"]), ("A01", {"total_tokens": 7}))
            for invalid in (a + end, a + b, a + chunk("other", []) + b + end):
                with self.assertRaises(ModelError):
                    send(invalid)

    def test_chat_tools_reassemble_fragments_and_isolate_next_question(self):
        from io import BytesIO

        def response(*parts):
            data = b""
            for delta, finish in parts:
                event = {"model": "m", "choices": [{"delta": delta, "finish_reason": finish}]}
                data += b"data: " + json.dumps(event).encode() + b"\n\n"
            wire = BytesIO(data + b"data: [DONE]\n\n")
            wire.status = 200
            return wire

        start = [
            {"id": f"id{i}", "index": i, "function": {"name": "list_snapshots", "arguments": "{"}}
            for i in (0, 1)
        ]
        end = [{"index": i, "function": {"arguments": "}"}} for i in (1, 0)]
        tool_turn = response(({"tool_calls": start}, None), ({"tool_calls": end}, "tool_calls"))
        api = session()
        with patch("client.transport.HTTPSConnection") as http:
            conn = http.return_value
            conn.getresponse.side_effect = [
                tool_turn,
                response(({"content": "done"}, "stop")),
                response(({"content": "fresh"}, "stop")),
            ]
            result = ask(self.client, "query", tools=Tools(api), stream=True)
            self.assertEqual((result["answer"], api.call.call_count), ("done", 2))
            self.client.complete_text("independent", stream=True, timeout=1)
            first, second, third = [json.loads(c.kwargs["body"]) for c in conn.request.call_args_list]
            self.assertEqual(first["tools"][0]["function"]["name"], "list_snapshots")
            self.assertEqual([m["tool_call_id"] for m in second["messages"][-2:]], ["id0", "id1"])
            self.assertEqual(third["messages"], [{"role": "user", "content": "independent"}])
            self.assertNotIn("tools", third)
