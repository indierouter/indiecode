#!/usr/bin/env python3
"""Exercise native Messages routing against an offline HTTP provider."""
import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from contextlib import contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from indiecode import anthropic as _anthropic
from indiecode import providers
from indiecode.state import BUILTIN_PROVIDERS, STATE


def event(kind, **fields):
    return f"event: {kind}\r\ndata: {json.dumps({'type': kind, **fields})}\r\n\r\n".encode()


@contextmanager
def provider_server(responses):
    requests = queue.Queue()
    responses = iter(responses)

    class Handler(BaseHTTPRequestHandler):
        def dispatch(self, payload):
            requests.put((self.path, {k.lower(): v for k, v in self.headers.items()}, payload))
            entry = next(responses)
            status, content_type, body = entry[:3]
            extra_headers = entry[3] if len(entry) > 3 else {}
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            for key, value in extra_headers.items():
                self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            if callable(body):
                body(self.wfile)
            else:
                self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

        def do_GET(self):
            self.dispatch(None)

        def do_POST(self):
            self.dispatch(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        worker = threading.Thread(target=httpd.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_port}/v1", requests
        finally:
            httpd.shutdown()
            worker.join(timeout=2)


class AnthropicTests(unittest.TestCase):
    def setUp(self):
        patches = patch.multiple(STATE, JSON_MODE=True, GLOBAL_USAGE=providers.UsageStats(), TUI=None)
        patches.start()
        self.addCleanup(patches.stop)

    def test_native_provider_configuration_and_compatibility_override(self):
        self.assertEqual(BUILTIN_PROVIDERS["anthropic"]["api"], "anthropic")
        with patch.multiple(STATE, PROVIDERS={
                "anthropic": {"base_url": "https://example.test/v1", "model": "compat"},
                "claude-gateway": {"base_url": "https://native.test/v1", "api": "anthropic",
                                   "model": "claude", "max_tokens": 1800,
                                   "prompt_caching": True, "prompt_cache_ttl": "1h"},
                "alias": {"base_url": "https://unused.test/v1", "model": "@claude-gateway"},
        }, ACTIVE_PROVIDER="anthropic", ACTIVE_MODEL_OVERRIDE=""):
            self.assertEqual(providers.RuntimeState.from_ref("@anthropic").api, "openai")
            runtime = providers.RuntimeState.from_ref("@alias")
            self.assertEqual((runtime.api, runtime.model_id, runtime.max_tokens),
                             ("anthropic", "claude", 1800))
            self.assertEqual((runtime.prompt_caching, runtime.prompt_cache_ttl), (True, "1h"))

    def test_json_reply_and_tool_history_with_images_and_cache_usage(self):
        usage = {"input_tokens": 100, "output_tokens": 20,
                 "cache_creation_input_tokens": 200, "cache_read_input_tokens": 500}
        response = {"content": [
            {"type": "text", "text": "Checking."},
            {"type": "tool_use", "id": "next", "name": "read", "input": {"path": "é.txt"}},
        ], "stop_reason": "tool_use", "usage": usage}
        schema = {"type": "object", "properties": {"path": {"type": "string"}}}
        tools = [{"type": "function", "function": {"name": "read", "description": "Read", "parameters": schema}}]
        calls = [{"id": key, "type": "function", "function": {"name": "read", "arguments": '{}'}}
                 for key in ("one", "two")]
        messages = [
            {"role": "system", "content": "System instructions"},
            {"role": "developer", "content": "Developer instructions"},
            {"role": "user", "content": [
                {"type": "text", "text": "Look"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                {"type": "image_url", "image_url": {"url": "https://example.test/image.png"}},
            ]},
            {"role": "assistant", "content": None, "tool_calls": calls},
            {"role": "tool", "tool_call_id": "one", "content": "result"},
            {"role": "tool", "tool_call_id": "two", "content": "ERROR: missing file"},
            {"role": "user", "content": "Continue"},
        ]
        original = json.dumps(messages)
        recorded = []
        session = SimpleNamespace(append=recorded.append)
        with (provider_server([(200, "application/json", response)]) as (url, requests),
              patch.object(STATE, "MODEL_PRICES_PER_M", {"claude": (3, 15)})):
            runtime = providers.RuntimeState(url, "local-key", "claude", api="anthropic", session=session,
                                             max_tokens=1800, prompt_caching=True, prompt_cache_ttl="1h",
                                             reasoning_effort="high")
            content, tool_calls, reasoning = providers.chat(messages, tools, stream=False, runtime=runtime)
            path, headers, payload = requests.get_nowait()
        self.assertEqual(path, "/v1/messages")
        self.assertEqual(headers["x-api-key"], "local-key")
        self.assertEqual(headers["anthropic-version"], "2023-06-01")
        self.assertNotIn("authorization", headers)
        self.assertNotIn("stream_options", payload)
        self.assertNotIn("reasoning_effort", payload)
        self.assertEqual(payload["max_tokens"], 1800)
        self.assertEqual(payload["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        self.assertEqual([block["text"] for block in payload["system"]],
                         ["System instructions", "Developer instructions"])
        self.assertEqual(payload["tools"], [{"name": "read", "description": "Read", "input_schema": schema}])
        self.assertEqual([turn["role"] for turn in payload["messages"]], ["user", "assistant", "user"])
        self.assertEqual([block["source"] for block in payload["messages"][0]["content"][1:]], [
            {"type": "base64", "media_type": "image/png", "data": "AAAA"},
            {"type": "url", "url": "https://example.test/image.png"},
        ])
        self.assertEqual(payload["messages"][1]["content"][0],
                         {"type": "tool_use", "id": "one", "name": "read", "input": {}})
        result_blocks = payload["messages"][2]["content"]
        self.assertEqual([b["type"] for b in result_blocks], ["tool_result", "tool_result", "text"])
        self.assertEqual([b["tool_use_id"] for b in result_blocks[:2]], ["one", "two"])
        self.assertTrue(result_blocks[1]["is_error"])
        self.assertEqual(json.dumps(messages), original)
        self.assertEqual((content, reasoning), ("Checking.", ""))
        self.assertEqual((tool_calls[0]["id"], tool_calls[0]["function"]["name"]), ("next", "read"))
        self.assertEqual(json.loads(tool_calls[0]["function"]["arguments"]), {"path": "é.txt"})
        self.assertEqual(runtime.usage.snapshot(), {
            "prompt_tokens": 800, "completion_tokens": 20, "total_tokens": 820,
            "requests": 1, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 500,
            "cost_usd": 0.00195,
        })
        self.assertEqual(recorded[0]["usage"]["input_tokens"], 100)
        self.assertEqual(recorded[0]["totals"], STATE.GLOBAL_USAGE.snapshot())

    def test_stream_emits_text_and_merges_cumulative_usage(self):
        stream = b"".join([
            event("message_start", message={"usage": {"input_tokens": 7, "output_tokens": 1,
                                                      "cache_read_input_tokens": 30}}),
            event("ping"),
            event("content_block_start", index=0, content_block={"type": "text", "text": ""}),
            event("content_block_delta", index=0, delta={"type": "text_delta", "text": "Read."}),
            event("content_block_stop", index=0),
            event("content_block_start", index=1,
                  content_block={"type": "tool_use", "id": "tool-one", "name": "read", "input": {}}),
            event("content_block_delta", index=1, delta={"type": "input_json_delta", "partial_json": '{"path":'}),
            event("content_block_delta", index=1, delta={"type": "input_json_delta", "partial_json": '"a"}'}),
            event("content_block_stop", index=1),
            event("message_delta", delta={"stop_reason": "tool_use"}, usage={"output_tokens": 4}),
            event("message_delta", delta={}, usage={"input_tokens": None, "output_tokens": 5}),
            event("message_stop"),
        ])
        abort = threading.Event()
        tui = SimpleNamespace(abort_event=abort, event_queue=queue.Queue())
        with (provider_server([(200, "text/event-stream", stream)]) as (url, requests),
              patch.object(STATE, "TUI", tui)):
            runtime = providers.RuntimeState(url, "key", "claude", api="anthropic", abort_evt=abort)
            text, calls, _ = providers.chat([{"role": "user", "content": "hello"}], runtime=runtime)
            _, headers, payload = requests.get_nowait()
        self.assertEqual(headers["accept"], "text/event-stream")
        self.assertNotIn("cache_control", payload)
        self.assertEqual(tui.event_queue.get_nowait(), ("content", "Read."))
        self.assertEqual(text, "Read.")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"path": "a"})
        snap = runtime.usage.snapshot()
        self.assertEqual((snap["prompt_tokens"], snap["completion_tokens"], snap["requests"]), (37, 5, 1))

    def test_model_listing_authentication_and_pagination(self):
        with provider_server([
            (200, "application/json", {"data": [{"id": "claude-a", "max_input_tokens": 200000}],
                                       "has_more": True, "last_id": "claude-a"}),
            (200, "application/json", {"data": [{"id": "claude-b"}], "has_more": False}),
        ]) as (url, requests):
            with patch.multiple(STATE, PROVIDERS={"native": {"api": "anthropic", "base_url": url,
                                                           "api_key": "test"}}, _MODELS_CACHE={}):
                models, error = providers.fetch_models_detail("native")
        self.assertEqual(error, "")
        self.assertEqual(models, [("claude-a", 200000), ("claude-b", None)])
        self.assertEqual(requests.get_nowait()[0], "/v1/models")
        path, headers, _ = requests.get_nowait()
        self.assertEqual(path, "/v1/models?after_id=claude-a")
        self.assertEqual(headers["x-api-key"], "test")

    def test_http_error_preserves_detail_and_classifies_context_overflow(self):
        error = {"type": "error", "error": {"type": "invalid_request_error", "message": "prompt is too long"}}
        with provider_server([(400, "application/json", error)]) as (url, requests):
            runtime = providers.RuntimeState(url, "key", "claude", api="anthropic")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                providers.chat([{"role": "user", "content": "hello"}], stream=False, runtime=runtime)
        self.assertEqual(requests.qsize(), 1)
        self.assertTrue(providers.is_context_overflow_error(caught.exception))
        self.assertEqual(json.loads(caught.exception.read()), error)
        caught.exception.close()

    def test_cli_executes_native_tool_and_replays_result(self):
        call = b"".join([
            event("content_block_start", index=0, content_block={
                "type": "tool_use", "id": "read-notes", "name": "read", "input": {"path": "notes.txt"}}),
            event("content_block_stop", index=0),
            event("message_delta", delta={"stop_reason": "tool_use"}),
            event("message_stop"),
        ])
        final = b"".join([
            event("content_block_start", index=0, content_block={"type": "text", "text": "File read."}),
            event("content_block_stop", index=0),
            event("message_delta", delta={"stop_reason": "end_turn"}),
            event("message_stop"),
        ])
        with (provider_server([
            (200, "application/json", {"data": [{"id": "test-claude", "max_input_tokens": 200000}]}),
            (200, "text/event-stream", call),
            (200, "text/event-stream", final),
        ]) as (url, requests), tempfile.TemporaryDirectory() as directory):
            home = Path(directory)
            project = home / "project"
            project.mkdir()
            (project / "notes.txt").write_text("native tool round trip\n")
            (home / "providers.json").write_text(json.dumps({"native": {"api": "anthropic", "base_url": url}}))
            env = dict(os.environ, HOME=str(home), INDIECODE_HOME=str(home), PYTHONPATH=str(ROOT),
                       INDIECODE_CWD=str(project))
            result = subprocess.run([
                sys.executable, "-m", "indiecode", "--json", "--plan", "--no-checkpoint", "--no-extensions",
                "--model", "@native:test-claude", "Read notes.txt",
            ], cwd=project, env=env, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(next(e for e in events if e["type"] == "done")["result"], "File read.")
        self.assertEqual(requests.get_nowait()[0], "/v1/models")
        self.assertEqual(requests.get_nowait()[0], "/v1/messages")
        _, _, tool_result_payload = requests.get_nowait()
        result_block = tool_result_payload["messages"][-1]["content"][0]
        self.assertEqual((result_block["type"], result_block["tool_use_id"]), ("tool_result", "read-notes"))
        self.assertIn("native tool round trip", result_block["content"])

    def test_stream_failure_does_not_retry_displayed_output_or_return_partial_tools(self):
        start = event("content_block_start", index=0, content_block={"type": "text", "text": "partial"})
        error = event("error", error={"type": "overloaded_error", "message": "try later"})
        with (provider_server([(200, "text/event-stream", start + error)]) as (url, requests),
              patch.object(STATE, "JSON_MODE", False), redirect_stdout(io.StringIO()) as display):
            runtime = providers.RuntimeState(url, "key", "claude", api="anthropic")
            with self.assertRaises(providers.ProviderError) as caught:
                providers.chat([{"role": "user", "content": "hello"}], runtime=runtime)
        self.assertEqual(caught.exception.error_type, "overloaded_error")
        self.assertEqual((display.getvalue(), requests.qsize()), ("partial\n", 1))

        incomplete = event("content_block_start", index=0,
                           content_block={"type": "tool_use", "id": "one", "name": "read", "input": {}})
        with provider_server([(200, "text/event-stream", incomplete)]) as (url, _):
            runtime = providers.RuntimeState(url, "key", "claude", api="anthropic")
            with self.assertRaisesRegex(RuntimeError, "missing message_stop"):
                providers.chat([{"role": "user", "content": "hello"}], retries=1, runtime=runtime)
        self.assertEqual(runtime.usage.snapshot()["requests"], 0)

    def test_cancel_interrupts_blocking_stream(self):
        abort, release = threading.Event(), threading.Event()
        failures = queue.Queue()
        tui = SimpleNamespace(abort_event=abort, event_queue=queue.Queue())

        def blocked_stream(out):
            out.write(event("content_block_start", index=0,
                            content_block={"type": "text", "text": "begun"}))
            out.flush()
            release.wait(timeout=5)

        with (provider_server([(200, "text/event-stream", blocked_stream)]) as (url, _),
              patch.object(STATE, "TUI", tui)):
            runtime = providers.RuntimeState(url, "key", "claude", api="anthropic", abort_evt=abort)

            def request():
                try:
                    providers.chat([{"role": "user", "content": "hello"}], runtime=runtime)
                except BaseException as error:
                    failures.put(error)

            worker = threading.Thread(target=request, daemon=True)
            worker.start()
            try:
                self.assertEqual(tui.event_queue.get(timeout=2), ("content", "begun"))
                abort.set()
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive())
                self.assertIsInstance(failures.get_nowait(), KeyboardInterrupt)
            finally:
                release.set()

    def test_codemode_failure_sets_is_error_on_tool_result(self):
        messages = [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "codemode", "arguments": "{}"}},
                {"id": "t2", "type": "function", "function": {"name": "codemode", "arguments": "{}"}},
                {"id": "t3", "type": "function", "function": {"name": "codemode", "arguments": "{}"}},
                {"id": "t4", "type": "function", "function": {"name": "codemode", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "t1", "name": "codemode",
             "content": "Script failed (0.12s)\nScript error: ValueError: bad"},
            {"role": "tool", "tool_call_id": "t2",
             "content": "Script failed (0.00s)\nScript error: SyntaxError"},
            {"role": "tool", "tool_call_id": "t3", "name": "codemode",
             "content": "Script completed (0.01s)\nok"},
            {"role": "tool", "tool_call_id": "t4", "name": "codemode",
             "content": "Script failed (0.01s)", "is_error": False},
        ]
        payload = _anthropic.build_payload(messages, None, model="claude", stream=False,
                                           max_tokens=100, cache_ttl=None)
        blocks = payload["messages"][1]["content"]
        self.assertTrue(blocks[0].get("is_error"))
        self.assertTrue(blocks[1].get("is_error"))
        self.assertNotIn("is_error", blocks[2])
        self.assertFalse(blocks[3].get("is_error"))

    def test_anthropic_fallback_uses_anthropic_retry_classification(self):
        ok_reply = {"content": [{"type": "text", "text": "from-fallback"}],
                    "stop_reason": "end_turn", "usage": {"input_tokens": 5, "output_tokens": 3}}
        err_body = {"type": "error", "error": {"type": "conflict_error", "message": "conflict"}}
        # HTTP 409 is Anthropic-retryable -> should fail over to fallback.
        with provider_server([
            (409, "application/json", err_body),
            (200, "application/json", ok_reply),
        ]) as (url, requests):
            with (patch.multiple(STATE, PROVIDERS={
                "primary": {"api": "anthropic", "base_url": url, "api_key": "k", "model": "claude-a"},
                "backup": {"api": "anthropic", "base_url": url, "api_key": "k", "model": "claude-b"},
            }, ACTIVE_PROVIDER="primary", ACTIVE_MODEL_OVERRIDE=""),
                  patch.object(STATE, "FALLBACK_MODEL", "@backup:claude-b", create=True)):
                runtime = providers.RuntimeState.from_ref("@primary:claude-a")
                text, _, _ = providers.chat([{"role": "user", "content": "hi"}],
                                            retries=1, stream=False, runtime=runtime)
            self.assertEqual(text, "from-fallback")
            self.assertEqual(requests.qsize(), 2)

        # HTTP 500 with x-should-retry: false must NOT fail over on Anthropic.
        with provider_server([
            (500, "application/json", err_body, {"x-should-retry": "false"}),
        ]) as (url, requests):
            with (patch.multiple(STATE, PROVIDERS={
                "primary": {"api": "anthropic", "base_url": url, "api_key": "k", "model": "claude-a"},
                "backup": {"api": "anthropic", "base_url": url, "api_key": "k", "model": "claude-b"},
            }, ACTIVE_PROVIDER="primary", ACTIVE_MODEL_OVERRIDE=""),
                  patch.object(STATE, "FALLBACK_MODEL", "@backup:claude-b", create=True)):
                runtime = providers.RuntimeState.from_ref("@primary:claude-a")
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    providers.chat([{"role": "user", "content": "hi"}],
                                   retries=1, stream=False, runtime=runtime)
                caught.exception.close()
            self.assertEqual(requests.qsize(), 1)

    def test_anthropic_model_listing_bounds_pagination(self):
        pages = ((200, "application/json", {"data": [{"id": f"m-{i}"}], "has_more": True, "last_id": f"c-{i}"})
                 for i in range(150))
        with provider_server(pages) as (url, requests):
            with self.assertRaisesRegex(RuntimeError, "pagination limit"):
                providers._get_models(url, "key", api="anthropic")
        self.assertEqual(requests.qsize(), 100)


if __name__ == "__main__":
    unittest.main()
