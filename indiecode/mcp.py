"""MCP stdio and Streamable HTTP clients.

Core configuration is injected dynamically so HARNESS_HOME/CWD changes and
transactional reloads behave exactly like the rest of the harness.
"""
import json
import os
import queue
import re
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from .execution_context import _tool_context
from . import permissions as _permissions
from .state import STATE, __version__, _log

_MAX_HTTP_RESPONSE_BYTES = 10 * 1024 * 1024


def _deliver_reply(waiter, reply):
    try:
        waiter.put_nowait(reply)
    except queue.Full:
        pass  # A duplicate reply or EOF can race with an already delivered reply.


def _is_response(msg):
    return (isinstance(msg, dict) and type(msg.get("id")) is int and "method" not in msg
            and ("result" in msg or "error" in msg))


class McpServer:
    """Stdio JSON-RPC client with deadlines, serialized calls, and reconnect.

    A single reader thread owns stdout; caller threads never race readline().
    RPC sends are serialized because stdio MCP servers are stateful and this
    keeps the implementation small while still failing every waiter on EOF.
    """
    def __init__(self, name: str, command: str, args=None, env=None, cwd=None,
                 timeout: int = 60, retry_on_error: bool = False):
        self.name = name
        self.command = command
        self.args = args or []
        self.env = env
        self.cwd = cwd
        self.timeout = timeout
        self.retry_on_error = bool(retry_on_error)
        self.idempotent_tools: set = set()
        self._needs_reconnect = False
        self.proc = None
        self._id = 0
        self._rpc_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending = {}
        self._reader = None
        self._closing = False

    def start(self):
        self.stop()
        self._closing = False
        self._needs_reconnect = False
        run_env = dict(os.environ)
        if self.env:
            run_env.update({k: os.path.expandvars(str(v)) for k, v in self.env.items()})
        self.proc = subprocess.Popen(
            [self.command, *self.args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=run_env, cwd=self.cwd, text=True, bufsize=1,
            start_new_session=(os.name == "posix"))
        self._reader = threading.Thread(target=self._reader_loop, args=(self.proc,), daemon=True)
        self._reader.start()
        try:
            self._rpc("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "indiecode", "version": __version__}})
            self._notify("notifications/initialized")
        except BaseException:
            self.stop()
            raise

    def _reader_loop(self, proc):
        error = None
        try:
            while True:
                line = proc.stdout.readline()
                if not line:
                    error = ConnectionError(f"MCP server '{self.name}' closed the connection")
                    break
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not _is_response(msg):
                    continue
                with self._pending_lock:
                    waiter = self._pending.get(msg.get("id"))
                if waiter is not None:
                    _deliver_reply(waiter, msg)
        except Exception as e:
            error = e
        finally:
            if error is not None and self.proc is proc:
                self._needs_reconnect = True
                self._fail_pending(error)

    def _fail_pending(self, error):
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for waiter in pending:
            _deliver_reply(waiter, error)

    def _send(self, msg: dict):
        if self.proc is None or self.proc.poll() is not None:
            raise ConnectionError(f"MCP server '{self.name}' is not running")
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def _rpc(self, method: str, params: dict | None = None):
        with self._rpc_lock:
            self._id += 1
            request_id = self._id
            waiter = queue.Queue(maxsize=1)
            with self._pending_lock:
                self._pending[request_id] = waiter
            try:
                self._send({"jsonrpc": "2.0", "id": request_id, "method": method,
                            "params": params or {}})
                deadline = time.monotonic() + self.timeout
                while True:
                    abort_evt = _tool_context().get("abort_evt")
                    if abort_evt is not None and abort_evt.is_set():
                        raise KeyboardInterrupt
                    try:
                        msg = waiter.get(timeout=min(0.1, max(0, deadline - time.monotonic())))
                        break
                    except queue.Empty:
                        if time.monotonic() >= deadline:
                            self._needs_reconnect = True
                            raise TimeoutError(
                                f"MCP server '{self.name}' timed out after {self.timeout}s: {method}")
                if isinstance(msg, BaseException):
                    self._needs_reconnect = True
                    raise msg
                if "error" in msg:
                    raise RuntimeError(f"MCP error: {msg['error']}")
                return msg.get("result", {})
            finally:
                with self._pending_lock:
                    self._pending.pop(request_id, None)

    def _notify(self, method: str, params: dict | None = None):
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def list_tools(self) -> list:
        tools = self._rpc("tools/list", {}).get("tools", [])
        for t in tools:
            ann = t.get("annotations") or {}
            if ann.get("readOnlyHint") or ann.get("idempotentHint"):
                self.idempotent_tools.add(t.get("name", ""))
        return tools

    def call_tool(self, tool: str, arguments: dict) -> str:
        # Reconnect BEFORE sending if a stdio server is dead or poisoned by a prior timeout.
        if (self._needs_reconnect
                or (not isinstance(self, HttpMcpServer)
                    and (self.proc is None or self.proc.poll() is not None))):
            self.start()
        try:
            result = self._rpc("tools/call", {"name": tool, "arguments": arguments})
        except (ConnectionError, TimeoutError, BrokenPipeError, OSError) as e:
            # Reconnect for future calls, but do NOT replay a potentially
            # side-effecting call unless explicitly marked idempotent.
            self.start()
            if tool in self.idempotent_tools or self.retry_on_error:
                result = self._rpc("tools/call", {"name": tool, "arguments": arguments})
            else:
                return (f"ERROR: MCP tool '{tool}' on '{self.name}' failed ({e}); "
                        "server reconnected (not auto-retried to avoid duplicate side effects)")
        parts = []
        for c in result.get("content", []):
            if c.get("type") == "text":
                parts.append(c.get("text", ""))
            else:
                parts.append(json.dumps(c)[:2000])
        if result.get("isError"):
            return "ERROR: " + "\n".join(parts)
        return "\n".join(parts) or "(empty result)"

    def stop(self):
        self._closing = True
        proc = self.proc
        self.proc = None
        self._fail_pending(ConnectionError(f"MCP server '{self.name}' stopped"))
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            if proc.poll() is None:
                try:
                    if os.name == "posix":
                        os.killpg(proc.pid, signal.SIGTERM)
                    else:
                        proc.terminate()
                    proc.wait(timeout=2)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    try:
                        if os.name == "posix":
                            os.killpg(proc.pid, signal.SIGKILL)
                        else:
                            proc.kill()
                    except ProcessLookupError:
                        pass
            try:
                if proc.stdout:
                    proc.stdout.close()
            except OSError:
                pass

class HttpMcpServer(McpServer):
    """Minimal MCP Streamable HTTP transport (JSON or SSE responses)."""
    def __init__(self, name: str, url: str, headers=None, timeout: int = 60,
                 retry_on_error: bool = False):
        super().__init__(name, "", timeout=timeout, retry_on_error=retry_on_error)
        self.url, self.headers = url, headers or {}
        self.session_id = None

    def _request(self, msg: dict, expect_response: bool = True):
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        headers.update({k: os.path.expandvars(str(v)) for k, v in self.headers.items()})
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(self.url, data=json.dumps(msg).encode(),
                                     headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            self.session_id = resp.headers.get("Mcp-Session-Id", self.session_id)
            if not expect_response:
                return {}
            content_type = resp.headers.get("Content-Type", "").partition(";")[0].strip().lower()
            if content_type == "text/event-stream":
                return self._read_response_event(resp, msg["id"])
            body = resp.read(_MAX_HTTP_RESPONSE_BYTES + 1)
        if len(body) > _MAX_HTTP_RESPONSE_BYTES:
            raise ValueError("MCP HTTP response too large")
        parsed = json.loads(body) if body else None
        if not _is_response(parsed) or parsed["id"] != msg["id"]:
            raise ConnectionError("MCP HTTP reply did not match the request")
        return parsed

    def _read_response_event(self, resp, request_id):
        remaining = _MAX_HTTP_RESPONSE_BYTES
        data_lines = []
        while True:
            line = resp.readline(remaining + 1)
            if not line:
                raise ConnectionError("MCP SSE stream ended without the requested response")
            remaining -= len(line)
            if remaining < 0:
                raise ValueError("MCP HTTP response too large")
            line = line.rstrip(b"\r\n")
            if line.startswith(b"data:"):
                data_lines.append(line[5:].removeprefix(b" "))
            elif not line and data_lines:
                data = b"\n".join(data_lines)
                data_lines.clear()
                if data and data != b"[DONE]":
                    parsed = json.loads(data)
                    if _is_response(parsed) and parsed["id"] == request_id:
                        return parsed

    def start(self):
        self.session_id = None
        self._rpc("initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "indiecode", "version": __version__}})
        self._notify("notifications/initialized")

    def _rpc(self, method: str, params: dict | None = None):
        with self._rpc_lock:
            self._id += 1
            response = self._request({"jsonrpc": "2.0", "id": self._id,
                                      "method": method, "params": params or {}},
                                     expect_response=True)
            if "error" in response:
                raise RuntimeError(f"MCP error: {response['error']}")
            return response.get("result", {})

    def _notify(self, method: str, params: dict | None = None):
        with self._rpc_lock:
            self._request({"jsonrpc": "2.0", "method": method, "params": params or {}},
                          expect_response=False)

    def stop(self):
        self.session_id = None

def _sanitize_tool_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", name)

def load_mcp_config(strict: bool = False) -> dict:
    """Merge user-level and project-level mcp.json (project overrides user).
    Project config only loads for trusted projects (it can execute code)."""
    servers = {}
    user_path = STATE.HARNESS_HOME / "mcp.json"
    proj_path = (STATE.CWD / ".indiecode" / "mcp.json"
                 if (STATE.CWD / ".indiecode" / "mcp.json").is_file()
                 else STATE.CWD / ".my-harness" / "mcp.json")
    for path in (user_path, proj_path):
        if not path.is_file():
            continue
        if path == proj_path and not _permissions.is_trusted(STATE.CWD):
            _log("[project mcp.json skipped: project not trusted (use --trust)]")
            continue
        try:
            from .workflows import extension_bytes
            cfg = json.loads(extension_bytes(path))
            servers.update(cfg.get("mcpServers", {}))
        except (json.JSONDecodeError, OSError) as e:
            _log(f"[mcp config {path} failed: {e}]")
            if strict:
                raise
    return servers

def connect_mcp_servers(strict: bool = False) -> list:
    """Connect to configured stdio/HTTP MCP servers; return (server, tool_schemas,
    tool_dispatch) entries. Rejects sanitized tool name collisions."""
    connected = []
    seen_tool_names: dict = {}
    for name, cfg in load_mcp_config(strict=strict).items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            _log(f"[mcp: invalid server name {name!r}, skipped]")
            continue
        if cfg.get("enabled") is False:
            continue
        if "command" not in cfg and "url" not in cfg:
            _log(f"[mcp: server {name!r} has no command/url, skipped]")
            continue
        server = None
        try:
            if "url" in cfg:
                server = HttpMcpServer(name, cfg["url"], cfg.get("headers"),
                                       cfg.get("timeout", 60),
                                       retry_on_error=bool(cfg.get("retry_on_error", False)))
            else:
                server = McpServer(
                    name, cfg["command"], cfg.get("args"), cfg.get("env"),
                    cfg.get("cwd"), cfg.get("timeout", 60),
                    retry_on_error=bool(cfg.get("retry_on_error", False)))
            server.start()
            schemas, dispatch = [], {}
            new_tool_names = {}
            for t in server.list_tools():
                tname = f"mcp__{_sanitize_tool_name(name)}__{_sanitize_tool_name(t['name'])}"
                prior = seen_tool_names.get(tname) or new_tool_names.get(tname)
                if prior:
                    msg = (f"MCP tool name collision: '{tname}' from server '{name}' "
                           f"(tool '{t['name']}') collides with {prior}")
                    if strict:
                        raise ValueError(msg)
                    _log(f"[mcp: {msg}; skipped]")
                    continue
                new_tool_names[tname] = f"{name}:{t['name']}"
                schemas.append({"type": "function", "function": {
                    "name": tname,
                    "description": t.get("description", ""),
                    "parameters": t.get("inputSchema", {"type": "object", "properties": {}})}})
                dispatch[tname] = t["name"]
            seen_tool_names.update(new_tool_names)
            connected.append((server, schemas, dispatch))
            _log(f"[mcp: connected {name!r} with {len(schemas)} tools]")
        except Exception as e:
            if server is not None:
                server.stop()
            _log(f"[mcp: server {name!r} failed: {type(e).__name__}: {e}]")
            if strict:
                for old_server, _, _ in connected:
                    old_server.stop()
                raise
    return connected

