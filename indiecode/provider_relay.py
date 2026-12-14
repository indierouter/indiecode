"""Per-worker model transport for Docker containers without a network route."""
import http.client
import json
import os
import socket
import socketserver
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from .anthropic import headers as anthropic_headers

BASE_URL = "http://indiecode-worker.invalid/v1"
SOCKET_PATH = "/run/indiecode-model.sock"
_MAX_REQUEST = 64 * 1024 * 1024


class WorkerConnection(http.client.HTTPConnection):
    """HTTP framing over the single bind-mounted Unix socket."""
    def __init__(self, timeout, path=SOCKET_PATH):
        super().__init__("indiecode-worker.invalid", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class _Handler(BaseHTTPRequestHandler):
    # Each request uses a new connection so an upstream stream cannot be reused.
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def address_string(self):
        return "worker"

    def setup(self):
        super().setup()
        relay = self.server.relay
        self.connection.settimeout(relay.timeout)
        with relay._lock:
            relay.client = self.connection

    def finish(self):
        relay = self.server.relay
        with relay._lock:
            if relay.client is self.connection:
                relay.client = None
        super().finish()

    def do_GET(self):
        if self.server.relay.closed.is_set():
            return
        path, _, query = self.path.partition("?")
        if path != "/v1/models":
            self.send_error(404)
            return
        route = "/models"
        if query:
            values = urllib.parse.parse_qs(query)
            if not self.server.relay.native or set(values) != {"after_id"} or len(values["after_id"]) != 1:
                self.send_error(400)
                return
            route += "?" + urllib.parse.urlencode({"after_id": values["after_id"][0]})
        self._forward(route)

    def do_POST(self):
        relay = self.server.relay
        if relay.closed.is_set():
            return
        route = "/messages" if relay.native else "/chat/completions"
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= _MAX_REQUEST or self.headers.get("Transfer-Encoding"):
                raise ValueError
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError
            if self.path != "/v1" + route:
                self.send_error(404)
                return
            body = json.loads(raw)
            if not isinstance(body, dict) or body.get("model") != relay.model:
                raise ValueError
        except (ValueError, RecursionError, OSError):
            if not relay.closed.is_set():
                try:
                    self.send_error(400, "invalid model request")
                except OSError:
                    pass
            return
        self._forward(route, json.dumps(body).encode())

    def _forward(self, route, body=None):
        relay = self.server.relay
        url = relay.url
        cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        upstream = cls(url.hostname, url.port, timeout=relay.timeout)
        response = None
        sent = False
        try:
            with relay._lock:
                if relay.closed.is_set():
                    return
                relay.upstream = upstream
                relay.upstream_sock = None
            # Never copy a request target, credentials or arbitrary headers from the worker.
            upstream.request(self.command, url.path.rstrip("/") + route, body=body, headers=relay.headers)
            with relay._lock:
                if relay.upstream is upstream:
                    relay.upstream_sock = upstream.sock
            if relay.closed.is_set():
                return
            response = upstream.getresponse()
            if 300 <= response.status < 400:
                self.send_error(502, "provider redirects disabled")
                return
            self.send_response(response.status)
            self.send_header("Content-Type", "application/json" if route == "/models" else
                             response.getheader("Content-Type", "application/json"))
            for header in ("Retry-After", "x-should-retry"):
                value = response.getheader(header)
                if value is not None:
                    cleaned = value.strip()
                    if cleaned and len(cleaned) <= 128 and "\r" not in cleaned and "\n" not in cleaned:
                        self.send_header(header, cleaned)
            self.end_headers()
            sent = True
            while not relay.closed.is_set():
                data = response.read1(65536)
                if not data:
                    break
                self.wfile.write(data)
        except (OSError, http.client.HTTPException, ValueError):
            if not sent and not relay.closed.is_set():
                try:
                    self.send_error(502, "provider connection failed")
                except OSError:
                    pass
        except AttributeError:
            if not relay.closed.is_set():
                raise
        finally:
            with relay._lock:
                if relay.upstream is upstream:
                    relay.upstream = None
                    relay.upstream_sock = None
            if response is not None:
                try:
                    response.close()
                except OSError:
                    pass
            try:
                upstream.close()
            except OSError:
                pass


class ProviderRelay:
    """Expose one model to one worker, keeping provider credentials on the host."""

    def __init__(self, config, timeout, uid):
        self.url = urllib.parse.urlsplit(config["base_url"])
        if (self.url.scheme not in ("http", "https") or not self.url.hostname or
                self.url.username is not None or self.url.query or self.url.fragment):
            raise ValueError("Docker model relay requires an HTTP(S) provider base URL without credentials or query")
        self.model = config["model"]
        self.native = config.get("api") == "anthropic"
        key = config.get("api_key") or ""
        self.headers = anthropic_headers(key) if self.native else {"Authorization": f"Bearer {key}"}
        self.headers["Content-Type"] = "application/json"
        self.timeout = timeout
        self._lock = threading.Lock()
        self._cleanup_lock = threading.Lock()
        self._cleaned_up = False
        self.upstream = None
        self.upstream_sock = None
        self.client = None
        self.closed = threading.Event()
        self.directory = tempfile.TemporaryDirectory(prefix="ic-model-", dir="/tmp")
        self.path = Path(self.directory.name) / "model.sock"
        try:
            self.server = socketserver.UnixStreamServer(str(self.path), _Handler)
        except OSError:
            self.directory.cleanup()
            raise
        try:
            self.server.relay = self
            self.server.timeout = 0.1
            if os.geteuid() == 0:
                os.chown(self.path, uid, -1)
            self.path.chmod(0o600)
            self.thread = threading.Thread(target=self._serve, daemon=True)
            self.thread.start()
        except BaseException:
            self.server.server_close()
            self.directory.cleanup()
            raise

    def _serve(self):
        # Serve serially. The worker cannot create unbounded host threads.
        try:
            while not self.closed.is_set():
                self.server.handle_request()
        finally:
            self._cleanup_resources()

    def _cleanup_resources(self):
        with self._cleanup_lock:
            if self._cleaned_up:
                return
            self._cleaned_up = True
        try:
            self.server.server_close()
        finally:
            self.directory.cleanup()

    def _abort_active(self):
        with self._lock:
            conn = self.upstream
            sock = self.upstream_sock
            client = self.client
        if conn is not None:
            conn_sock = getattr(conn, "sock", None)
            for active_sock in {s for s in (conn_sock, sock) if s is not None}:
                try:
                    active_sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass
        elif sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if client is not None:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self):
        self.closed.set()
        deadline = time.monotonic() + 2.0
        while self.thread.is_alive() and time.monotonic() < deadline:
            self._abort_active()
            self.thread.join(timeout=0.1)
        if not self.thread.is_alive():
            self._cleanup_resources()
        else:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
