#!/usr/bin/env python3
"""Scripted OpenAI-compatible server for deterministic offline integration tests."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeOpenAI:
    def __init__(self):
        self.requests = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def start(self):
        self.thread.start()
        return self

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def __enter__(self):
        return self.start()

    def __exit__(self, *args):
        self.close()

    def _handler(fake):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, payload, status=200):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.endswith("/models"):
                    self._json({"data": [{"id": "fake-model", "max_model_len": 8192}]})
                else:
                    self._json({"error": "not found"}, 404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length))
                fake.requests.append(payload)
                messages = payload.get("messages", [])
                last = messages[-1] if messages else {}
                text = " ".join(str(m.get("content") or "") for m in messages
                                if m.get("role") == "user")
                # A tool result means the scripted bash call has completed.
                if last.get("role") == "tool":
                    answer = "tool completed"
                    self._answer(payload, answer)
                elif "2+2" in text:
                    self._answer(payload, "Four")
                elif "sleep 30" in text:
                    self._answer(payload, "", tool_call={
                        "id": "call_sleep", "type": "function", "function": {
                            "name": "bash", "arguments": json.dumps({
                                "command": "sleep 30"})}})
                elif "run quick" in text:
                    self._answer(payload, "", tool_call={
                        "id": "call_quick", "type": "function", "function": {
                            "name": "bash", "arguments": json.dumps({
                                "command": "printf integration-ok"})}})
                else:
                    self._answer(payload, "fake answer")

            def _answer(self, payload, content, tool_call=None):
                message = {"role": "assistant", "content": content}
                if tool_call:
                    message["tool_calls"] = [tool_call]
                usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
                if not payload.get("stream"):
                    self._json({"choices": [{"message": message}], "usage": usage})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                delta = {"content": content} if content else {}
                if tool_call:
                    delta["tool_calls"] = [{"index": 0, **tool_call}]
                chunks = [{"choices": [{"delta": delta}]},
                          {"choices": [], "usage": usage}]
                for chunk in chunks:
                    self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        return Handler
