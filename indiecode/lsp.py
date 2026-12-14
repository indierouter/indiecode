"""Bounded, one-shot Language Server Protocol client over stdio."""
import argparse
import json
import math
import os
import queue
import signal
import stat
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import unquote, urlsplit


_MAX_HEADER = 8192
_MAX_FRAME = 4 * 1024 * 1024
_MAX_SOURCE = 512 * 1024
_ENCODINGS = {"utf-8": ("utf-8", 1), "utf-16": ("utf-16-le", 2), "utf-32": ("utf-32-le", 4)}
_LANGUAGES = {
    ".c": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".h": "cpp",
    ".hh": "cpp", ".hpp": "cpp", ".hxx": "cpp", ".m": "objective-c", ".mm": "objective-cpp",
    ".py": "python", ".pyi": "python", ".js": "javascript", ".mjs": "javascript",
    ".cjs": "javascript", ".jsx": "javascriptreact", ".ts": "typescript",
    ".mts": "typescript", ".cts": "typescript", ".tsx": "typescriptreact",
    ".go": "go", ".rs": "rust", ".java": "java", ".cs": "csharp", ".rb": "ruby",
    ".lua": "lua", ".sh": "shellscript", ".swift": "swift", ".zig": "zig", ".php": "php",
}
_METHODS = {
    "definition": "textDocument/definition",
    "type-definition": "textDocument/typeDefinition",
    "references": "textDocument/references",
    "hover": "textDocument/hover",
    "symbols": "textDocument/documentSymbol",
    "rename": "textDocument/rename",
}
_POSITION_ACTIONS = {"definition", "type-definition", "references", "hover", "rename"}


class LSPError(Exception):
    """The language server could not complete the request."""


def _canonical_uri(uri):
    if not isinstance(uri, str):
        return None
    parts = urlsplit(uri)
    if parts.scheme.lower() != "file" or not parts.path:
        return uri
    if parts.netloc and parts.netloc.lower() != "localhost":
        return uri
    path_str = unquote(parts.path)
    if os.name == "nt" and len(path_str) >= 3 and path_str[0] == "/" and path_str[2] == ":":
        path_str = path_str[1:]
    try:
        return Path(path_str).resolve().as_uri()
    except (OSError, ValueError):
        return uri


def _read_frames(pipe):
    buffer = bytearray()
    length = None
    while True:
        if length is None:
            end = buffer.find(b"\r\n\r\n")
            if end < 0:
                if len(buffer) >= _MAX_HEADER:
                    raise LSPError("Language server header exceeds the size limit")
            else:
                if end + 4 > _MAX_HEADER:
                    raise LSPError("Language server header exceeds the size limit")
                headers = [line.partition(b":") for line in buffer[:end].split(b"\r\n")]
                lengths = [value.strip() for name, _, value in headers if name.lower() == b"content-length"]
                if len(lengths) != 1 or not lengths[0].isdigit() or len(lengths[0]) > 8:
                    raise LSPError("Invalid Content-Length from language server")
                length = int(lengths[0])
                if not 0 < length <= _MAX_FRAME:
                    raise LSPError("Language server message exceeds the size limit")
                del buffer[:end + 4]
        if length is not None and len(buffer) >= length:
            try:
                message = json.loads(buffer[:length].decode("utf-8"))
            except (ValueError, RecursionError) as exc:
                raise LSPError("Invalid JSON from language server") from exc
            del buffer[:length]
            length = None
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise LSPError("Invalid JSON-RPC message from language server")
            yield message
            continue
        chunk = pipe.read(32768)
        if not chunk:
            raise LSPError("Language server closed its output")
        buffer.extend(chunk)


class _Client:
    def __init__(self, root, command):
        self.root = root
        self.process = subprocess.Popen(
            command, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0, start_new_session=os.name == "posix",
        )
        self.incoming = queue.Queue(512)
        self.outgoing = queue.Queue(64)
        self.buffered = deque()
        self.stopping = threading.Event()
        self.deadline = 0.0
        self.sequence = 0
        self.initialized = False
        self.uri = None
        self.diagnostics = None
        self.read_thread = threading.Thread(target=self._read, daemon=True)
        self.write_thread = threading.Thread(target=self._write, daemon=True)
        self.read_thread.start()
        self.write_thread.start()

    def _emit(self, message):
        while not self.stopping.is_set():
            try:
                self.incoming.put(message, timeout=0.05)
                return
            except queue.Full:
                continue

    def _read(self):
        try:
            for message in _read_frames(self.process.stdout):
                self._emit(message)
                if self.stopping.is_set():
                    return
        except (LSPError, OSError, ValueError) as exc:
            self._emit(exc)

    def _write(self):
        while not self.stopping.is_set():
            try:
                data, sent = self.outgoing.get(timeout=0.05)
            except queue.Empty:
                continue
            try:
                pending = memoryview(data)
                while pending:
                    count = self.process.stdin.write(pending)
                    if not count:
                        raise LSPError("Language server closed its input")
                    pending = pending[count:]
            except (LSPError, OSError, ValueError) as exc:
                sent.put(exc)
            else:
                sent.put(None)

    def _time_left(self):
        time_left = self.deadline - time.monotonic()
        if time_left <= 0:
            raise LSPError("Language server request timed out")
        return time_left

    def _drain_notifications(self):
        while len(self.buffered) < 512:
            try:
                message = self.incoming.get_nowait()
            except queue.Empty:
                return
            if not isinstance(message, Exception) and "id" not in message and "method" in message:
                self._handle_server_message(message)
            else:
                self.buffered.append(message)

    def _send(self, **message):
        body = json.dumps({"jsonrpc": "2.0", **message}).encode("utf-8")
        if len(body) > _MAX_FRAME:
            raise LSPError("Language server request exceeds the size limit")
        frame = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        sent = queue.Queue(1)
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise LSPError("Language server write timed out")
        try:
            self.outgoing.put((frame, sent), timeout=remaining)
        except queue.Full as exc:
            raise LSPError("Language server write timed out") from exc
        while True:
            self._drain_notifications()
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise LSPError("Language server write timed out")
            try:
                error = sent.get(timeout=min(0.02, remaining))
                break
            except queue.Empty:
                continue
        if error is not None:
            raise LSPError(f"Language server write failed: {error}") from error

    def notify(self, method, params=None):
        if params is None:
            self._send(method=method)
        else:
            self._send(method=method, params=params)

    def _receive(self):
        if self.buffered:
            message = self.buffered.popleft()
        else:
            try:
                message = self.incoming.get(timeout=self._time_left())
            except queue.Empty as exc:
                raise LSPError("Language server request timed out") from exc
        if isinstance(message, Exception):
            raise LSPError(str(message)) from message
        return message

    def _handle_server_message(self, message):
        method = message.get("method")
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        if "id" not in message:
            if (method == "textDocument/publishDiagnostics"
                    and self.uri is not None
                    and _canonical_uri(params.get("uri")) == _canonical_uri(self.uri)):
                version = params.get("version")
                if version in (None, 1) and isinstance(params.get("diagnostics"), list):
                    self.diagnostics = params["diagnostics"]
            return
        if method == "workspace/configuration":
            items = params.get("items")
            result = [None] * len(items) if isinstance(items, list) else []
        elif method == "workspace/workspaceFolders":
            result = self.workspace_folders()
        elif method in ("window/workDoneProgress/create", "client/registerCapability"):
            result = None
        elif method == "workspace/applyEdit":
            result = {"applied": False, "failureReason": "indiecode LSP queries only preview edits"}
        else:
            self._send(id=message["id"], error={"code": -32601, "message": "Method not supported"})
            return
        self._send(id=message["id"], result=result)

    def request(self, method, params=None):
        self.sequence += 1
        request_id = self.sequence
        if params is None:
            self._send(id=request_id, method=method)
        else:
            self._send(id=request_id, method=method, params=params)
        while True:
            message = self._receive()
            if "method" not in message and type(message.get("id")) is int and message["id"] == request_id:
                if "error" in message:
                    error = message["error"]
                    reason = error.get("message") if isinstance(error, dict) else error
                    raise LSPError(f"{method} failed: {reason}")
                if "result" not in message:
                    raise LSPError(f"{method} response missing result")
                return message["result"]
            if "method" in message:
                self._handle_server_message(message)

    def workspace_folders(self):
        return [{"uri": self.root.as_uri(), "name": self.root.name or str(self.root)}]

    def initialize(self):
        result = self.request("initialize", {
            "processId": os.getpid(),
            "clientInfo": {"name": "indiecode"},
            "rootUri": self.root.as_uri(),
            "workspaceFolders": self.workspace_folders(),
            "capabilities": {
                "general": {"positionEncodings": list(_ENCODINGS)},
                "workspace": {"workspaceFolders": True, "configuration": True,
                              "workspaceEdit": {"documentChanges": True}},
                "textDocument": {"definition": {"linkSupport": True},
                                 "typeDefinition": {"linkSupport": True},
                                 "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                                 "publishDiagnostics": {},
                                 "diagnostic": {}},
            },
        })
        if not isinstance(result, dict) or not isinstance(result.get("capabilities"), dict):
            raise LSPError("Language server returned invalid capabilities")
        capabilities = result["capabilities"]
        encoding = capabilities.get("positionEncoding", "utf-16")
        if not isinstance(encoding, str) or encoding not in _ENCODINGS:
            raise LSPError(f"Unsupported language server position encoding: {encoding}")
        self.notify("initialized", {})
        self.initialized = True
        return capabilities, encoding

    def open_document(self, uri, language, source):
        self.uri = uri
        self.notify("textDocument/didOpen", {"textDocument": {
            "uri": uri, "languageId": language, "version": 1, "text": source,
        }})

    def get_diagnostics(self, params, capabilities):
        if isinstance(capabilities.get("diagnosticProvider"), dict):
            return self.request("textDocument/diagnostic", params)
        while self.diagnostics is None:
            message = self._receive()
            if "method" in message:
                self._handle_server_message(message)
        return {"kind": "full", "items": self.diagnostics}

    def close(self):
        try:
            if self.initialized and self.process.poll() is None:
                self.deadline = time.monotonic() + 0.5
                try:
                    if self.uri:
                        self.notify("textDocument/didClose", {"textDocument": {"uri": self.uri}})
                    self.request("shutdown")
                    self.notify("exit")
                    self.process.wait(timeout=self._time_left())
                except (LSPError, OSError, subprocess.TimeoutExpired):
                    pass
            self.stopping.set()
            if self.process.poll() is None:
                if os.name == "posix":
                    # The server can leave child processes holding the stdio pipes open.
                    try:
                        os.killpg(self.process.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                else:
                    try:
                        self.process.kill()
                    except OSError:
                        pass
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            self.read_thread.join(timeout=0.1)
            self.write_thread.join(timeout=0.1)
        finally:
            for pipe in (self.process.stdin, self.process.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except (OSError, ValueError):
                        pass


def _position(source, line, column, encoding):
    # LSP counts CRLF, LF and CR as line breaks. Keep the final empty line.
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not 1 <= line <= len(lines) or not 1 <= column <= len(lines[line - 1]) + 1:
        raise ValueError("Line or column is outside the document")
    codec, unit = _ENCODINGS[encoding]
    character = len(lines[line - 1][:column - 1].encode(codec)) // unit
    return {"line": line - 1, "character": character}


def _document(root, file):
    path = (root / file).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("The document must be a file inside the workspace")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("The document must be a regular file")
        source = stream.read(_MAX_SOURCE + 1)
    if len(source) > _MAX_SOURCE:
        raise ValueError("The document exceeds the 512 KiB size limit")
    return path, source.decode("utf-8")


def query(root, command, action, file, *, line=None, column=None, new_name=None,
          language=None, timeout=10):
    """Run a one-shot LSP query. Coordinates are one-based Unicode code points."""
    if action not in {*_METHODS, "diagnostics"}:
        raise ValueError(f"Unknown LSP action: {action}")
    if isinstance(command, str) or not command:
        raise ValueError("An explicit language server command is required")
    if not math.isfinite(timeout) or not 0 < timeout <= 120:
        raise ValueError("Timeout must be greater than 0 and at most 120 seconds")
    if action in _POSITION_ACTIONS and (line is None or column is None):
        raise ValueError("A line and column are required")
    if action == "rename" and not new_name:
        raise ValueError("A new name is required for rename preview")
    root = Path(root).resolve(strict=True)
    path, source = _document(root, file)
    language = language or _LANGUAGES.get(path.suffix.lower())
    if not language:
        raise ValueError("Specify --language for this document type")
    if line is not None and column is not None:
        _position(source, line, column, "utf-16")
    uri = path.as_uri()
    params = {"textDocument": {"uri": uri}}
    client = _Client(root, command)
    client.deadline = time.monotonic() + timeout
    try:
        capabilities, encoding = client.initialize()
        client.open_document(uri, language, source)
        if action == "diagnostics":
            result = client.get_diagnostics(params, capabilities)
        else:
            if action in _POSITION_ACTIONS:
                params["position"] = _position(source, line, column, encoding)
            if action == "references":
                params["context"] = {"includeDeclaration": True}
            if action == "rename":
                params["newName"] = new_name
            result = client.request(_METHODS[action], params)
        return {"uri": uri, "positionEncoding": encoding, "result": result}
    finally:
        client.close()


def run_cli(argv, *, cwd=None):
    parser = argparse.ArgumentParser(prog="ic lsp", description="Query an explicitly selected language server")
    parser.add_argument("--cwd", type=Path, default=cwd or Path.cwd())
    parser.add_argument("--server", required=True, metavar="EXECUTABLE")
    parser.add_argument("--server-arg", action="append", default=[], metavar="ARG")
    parser.add_argument("--language", help="override the document's LSP language ID")
    parser.add_argument("--timeout", type=float, default=10, metavar="SECONDS")
    actions = parser.add_subparsers(dest="action", required=True)
    for action in (*_METHODS, "diagnostics"):
        sub = actions.add_parser(action, help="preview a rename" if action == "rename" else None)
        sub.add_argument("file", type=Path)
        if action in _POSITION_ACTIONS:
            sub.add_argument("line", type=int)
            sub.add_argument("column", type=int)
        if action == "rename":
            sub.add_argument("new_name")
    args = vars(parser.parse_args(argv))
    command = [args.pop("server"), *args.pop("server_arg")]
    root = args.pop("cwd")
    try:
        print(json.dumps(query(root, command, **args), indent=2))
    except (OSError, RuntimeError, ValueError, LSPError) as exc:
        print(f"ic lsp: {ascii(str(exc))}", file=sys.stderr)
        return 1
    return 0
