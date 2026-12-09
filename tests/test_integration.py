#!/usr/bin/env python3
"""Deterministic offline integration tests against fake_openai.py."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_openai import FakeOpenAI


def run_json(prompt):
    with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as cwd:
        with FakeOpenAI() as fake:
            env = dict(os.environ, HARNESS_HOME=home, HARNESS_CWD=cwd,
                       HARNESS_BASE_URL=fake.base_url, HARNESS_MODEL="fake-model")
            proc = subprocess.run([sys.executable, str(ROOT / "harness.py"),
                                   "--json", prompt], env=env, text=True,
                                  capture_output=True, timeout=20)
            assert proc.returncode == 0, proc.stderr
            events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
            return events, fake.requests


def test_basic_answer_and_usage():
    events, requests = run_json("hello")
    done = next(e for e in events if e.get("type") == "done")
    assert done["result"] == "fake answer"
    usage = next(e for e in events if e.get("type") == "usage")
    assert usage["total_tokens"] == 15
    assert requests[0]["stream_options"] == {"include_usage": True}


def test_tool_roundtrip_and_live_output_event():
    events, requests = run_json("run quick")
    assert any(e.get("type") == "bash_output" and "integration-ok" in e.get("chunk", "")
               for e in events)
    result = next(e for e in events if e.get("type") == "tool_result")
    assert result["ok"] and "integration-ok" in result["result"]
    assert next(e for e in events if e.get("type") == "done")["result"] == "tool completed"
    assert len(requests) == 2 and requests[1]["messages"][-1]["role"] == "tool"


def test_http_mcp_json_sse_and_session():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    sys.path.insert(0, str(ROOT))
    import indiecode as h
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            method = msg.get("method")
            if method == "notifications/initialized":
                self.send_response(202); self.end_headers(); return
            if method == "initialize": result = {"capabilities": {}}
            elif method == "tools/list": result = {"tools": [{"name": "add", "inputSchema": {}}]}
            else:
                args = msg.get("params", {}).get("arguments", {})
                result = {"content": [{"type": "text", "text": str(args.get("a", 0) + args.get("b", 0))}]}
            response = {"jsonrpc": "2.0", "id": msg.get("id"), "result": result}
            if method == "tools/call":
                body = b"data: " + json.dumps(response).encode() + b"\n\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
            else:
                body = json.dumps(response).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            self.send_header("Mcp-Session-Id", "session-1")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = h.HttpMcpServer("http", f"http://127.0.0.1:{server.server_port}/mcp", timeout=2)
        client.start()
        assert client.session_id == "session-1"
        assert client.list_tools()[0]["name"] == "add"
        assert client.call_tool("add", {"a": 4, "b": 7}) == "11"
        client.stop()
    finally:
        server.shutdown(); server.server_close()


def test_image_attachment_sent_as_content_parts():
    with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as cwd:
        Path(cwd, "pixel.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        with FakeOpenAI() as fake:
            env = dict(os.environ, HARNESS_HOME=home, HARNESS_CWD=cwd,
                       HARNESS_BASE_URL=fake.base_url, HARNESS_MODEL="fake-model")
            proc = subprocess.run([sys.executable, str(ROOT / "harness.py"), "--json",
                                   "look @pixel.png"], env=env, text=True,
                                  capture_output=True, timeout=20)
            assert proc.returncode == 0, proc.stderr
            content = fake.requests[0]["messages"][-1]["content"]
            assert isinstance(content, list)
            assert content[-1]["type"] == "image_url"
            assert content[-1]["image_url"]["url"].startswith("data:image/png;base64,")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__} OK")
    print(f"\nALL {len(tests)} INTEGRATION TESTS PASSED")
