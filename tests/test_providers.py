#!/usr/bin/env python3
"""Offline provider routing, SSE, and MCP transport regression tests."""
import io
import json
import os
import queue
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from indiecode import STATE, commands, mcp, providers


class Stream(io.BytesIO):
    headers = {"Content-Type": "text/event-stream; charset=utf-8"}

    def read(self, *args):
        raise AssertionError("SSE must be read incrementally")


class ProviderTests(unittest.TestCase):
    def test_selected_models_override_provider_defaults_on_subsequent_turns(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / "providers.json").write_text(json.dumps({"providers": {
                "primary": {"base_url": "http://primary/v1", "model": "p0", "default": True},
                "secondary": {"base_url": "http://secondary/v1", "model": "s0"},
                "manual": {"base_url": "http://manual/v1"},
            }}))
            with (patch.dict(os.environ, INDIECODE_PROVIDER="", HARNESS_PROVIDER=""),
                  patch.multiple(STATE, HARNESS_HOME=home, PROVIDERS={}, USER_PROVIDERS={},
                                 PROVIDER_OVERRIDE="", ACTIVE_PROVIDER="env", _KEY_CMD_CACHE={},
                                 ACTIVE_MODEL_OVERRIDE="", MODEL="fallback"),
                  patch.object(providers, "detect_context_tokens", return_value=None),
                  patch.object(providers, "fetch_models_detail", return_value=([], ""))):
                providers.select_model("cli-selection")
                self.assertEqual(providers.resolve_model_ref(None),
                                 ("http://primary/v1", "", "cli-selection"))
                commands.cmd_model("@secondary:", None)
                self.assertEqual(providers.resolve_model_ref(None),
                                 ("http://secondary/v1", "", "s0"))
                commands.cmd_model("new-id", None)
                providers.load_providers()
                self.assertEqual(providers.resolve_model_ref(None),
                                 ("http://secondary/v1", "", "new-id"))
                commands.cmd_model("@manual:", None)
                self.assertEqual(providers.resolve_model_ref(None),
                                 ("http://manual/v1", "", "new-id"))
                commands.cmd_providers("primary")
                self.assertEqual(providers.resolve_model_ref(None),
                                 ("http://primary/v1", "", "p0"))

    def test_indirect_models_apply_the_destination_provider_settings(self):
        with patch.multiple(STATE, PROVIDERS={
                "alias": {"base_url": "http://alias/v1", "model": "@other"},
                "other": {"base_url": "http://other/v1", "model": "resolved",
                          "reasoning_effort": "high", "timeout": 12,
                          "capabilities": {"stream": False}},
        }, ACTIVE_PROVIDER="alias", ACTIVE_MODEL_OVERRIDE="", MODEL="fallback", REASONING_EFFORT=""):
            runtime = providers.RuntimeState.from_ref(None)
            self.assertEqual((runtime.base_url, runtime.model_id), ("http://other/v1", "resolved"))
            self.assertEqual(runtime.reasoning_effort, "high")
            self.assertEqual(runtime.request_timeout, 12)
            self.assertEqual(runtime.model_capabilities, {"stream": False})

    def test_stream_requires_completion_and_rejects_malformed_data(self):
        partial = b'data: {"choices":[{"delta":{"content":"partial"}}]}\n'
        tool = b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call-1",'
        tool += b'"function":{"name":"read","arguments":"{"}}]}}]}\n'
        stop = b'data: {"choices":[{"delta":null,"finish_reason":"stop"}]}\n'
        with patch.object(STATE, "JSON_MODE", True):
            for lines, error in (([partial], "missing completion marker"),
                                 ([tool], "missing completion marker"),
                                 ([partial, b"data: {\"truncated\"\n"], "malformed data")):
                with self.subTest(lines=lines), self.assertRaisesRegex(RuntimeError, error):
                    providers._read_stream_plain(lines, [], [], {})
            for last in (stop, b"data: [DONE]\n"):
                content = []
                providers._read_stream_plain([partial, last], content, [], {})
                self.assertEqual(content, ["partial"])

    def test_cancelling_stream_unblocks_a_real_http_response(self):
        release = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"partial"}}]}\n')
                self.wfile.flush()
                release.wait(timeout=5)

            def log_message(self, *args):
                pass

        abort = threading.Event()
        tui = SimpleNamespace(abort_event=abort, event_queue=queue.Queue())
        failures = queue.Queue()
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd, patch.object(STATE, "TUI", tui):
            server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            server_thread.start()
            runtime = providers.RuntimeState(f"http://127.0.0.1:{httpd.server_port}/v1", "",
                                             "local", abort_evt=abort, request_timeout=5)

            def request():
                try:
                    providers.chat([], retries=1, runtime=runtime)
                except BaseException as error:
                    failures.put(error)

            worker = threading.Thread(target=request, daemon=True)
            worker.start()
            try:
                self.assertEqual(tui.event_queue.get(timeout=2), ("content", "partial"))
                abort.set()
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive())
                self.assertIsInstance(failures.get_nowait(), KeyboardInterrupt)
            finally:
                release.set()
                httpd.shutdown()
                server_thread.join(timeout=2)

    def test_post_json_respects_uppercase_and_all_proxy_env_vars(self):
        for var in ("HTTPS_PROXY", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
            with (self.subTest(var=var),
                  patch.dict(os.environ, {var: "http://proxy.invalid:8080"}, clear=True),
                  patch.object(providers.urllib.request, "urlopen", return_value="via-urllib") as urlopen,
                  patch.object(providers, "_checkout_http_conn",
                               side_effect=AssertionError("should use urllib when proxy is set"))):
                result = providers._post_json({"a": 1}, "https://api.example/v1/chat/completions", {}, 5)
                self.assertEqual(result, "via-urllib")
                self.assertEqual(urlopen.call_count, 1)

        # Worker relay socket host must still bypass proxy environment variables.
        class DummyResp:
            status = 200
            reason = "OK"
            headers = {}
            will_close = True
            def close(self): pass
        class DummyConn:
            sock = None
            def request(self, *args, **kwargs): pass
            def getresponse(self): return DummyResp()
            def close(self): pass
        with (patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.invalid:8080"}, clear=True),
              patch.object(providers.urllib.request, "urlopen",
                           side_effect=AssertionError("worker relay must bypass proxy")),
              patch.object(providers, "_checkout_http_conn",
                           return_value=(("http", "indiecode-worker.invalid", 80), DummyConn(), False))):
            resp = providers._post_json({"a": 1}, "http://indiecode-worker.invalid/v1/chat/completions", {}, 5)
            resp.close()

    def test_usage_stats_clamps_malformed_cache_counts(self):
        with patch.object(STATE, "MODEL_PRICES_PER_M", {"claude": (3.0, 15.0)}):
            stats = providers.UsageStats()
            stats.add({"prompt_tokens": 100, "completion_tokens": 10, "cache_read_input_tokens": 500}, "claude")
            self.assertGreaterEqual(stats.snapshot()["cost_usd"], 0.0)
            self.assertEqual(stats.snapshot()["cost_usd"], 0.0003)

            stats2 = providers.UsageStats()
            stats2.add({"prompt_tokens": 100, "completion_tokens": 0,
                        "cache_creation_input_tokens": 50,
                        "cache_creation": {"ephemeral_1h_input_tokens": 200}}, "claude")
            self.assertGreaterEqual(stats2.snapshot()["cost_usd"], 0.0)
            # uncached=50*3=150, short_writes=0, long_writes=200*6=1200 -> 1350/1e6 = 0.00135
            self.assertEqual(stats2.snapshot()["cost_usd"], 0.00135)

    def test_read_stream_plain_finishes_output_on_error(self):
        def broken_stream():
            yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n'
            raise ConnectionError("dropped")

        buf = io.StringIO()
        with (patch.object(STATE, "JSON_MODE", False), patch.object(STATE, "TUI", None),
              redirect_stdout(buf)):
            with self.assertRaises(ConnectionError):
                providers._read_stream_plain(broken_stream(), [], [], {})
        self.assertEqual(buf.getvalue(), "partial\n")


class McpTransportTests(unittest.TestCase):
    def test_http_sse_reads_multiline_reply_and_ignores_unrelated_messages(self):
        response = Stream(
            b": keepalive\r\n\r\n"
            b'data: {"jsonrpc":"2.0","id":99,"result":{}}\r\n\r\n'
            b'data: {"jsonrpc":"2.0","id":1,"method":"ping"}\n\n'
            b'data: {"jsonrpc":"2.0","id":1,\r\n'
            b'data: "result":{"tools":[]}}\r\n\r\n'
        )
        server = mcp.HttpMcpServer("test", "http://example.test/mcp")
        with patch.object(mcp.urllib.request, "urlopen", return_value=response):
            self.assertEqual(server.list_tools(), [])
        self.assertTrue(response.closed)

    def test_http_mcp_rejects_json_reply_with_a_different_request_id(self):
        response = io.BytesIO(b'{"jsonrpc":"2.0","id":2,"result":{}}')
        response.headers = {"Content-Type": "application/json"}
        server = mcp.HttpMcpServer("test", "http://example.test/mcp")
        with (patch.object(mcp.urllib.request, "urlopen", return_value=response),
              self.assertRaisesRegex(ConnectionError, "did not match")):
            server.list_tools()


if __name__ == "__main__":
    unittest.main()
