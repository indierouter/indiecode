"""Native LSP framing, cleanup and clangd integration."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
TEST = Path(__file__).resolve()
sys.path.insert(0, str(ROOT))
from indiecode import lsp


def fake_server(mode):
    incoming = sys.stdin.buffer
    outgoing = sys.stdout.buffer
    events = []

    def receive():
        line = incoming.readline()
        if not line:
            raise EOFError
        name, length = line.split(b":", 1)
        assert name == b"Content-Length" and incoming.readline() == b"\r\n"
        return json.loads(incoming.read(int(length)))

    def send(**record):
        body = json.dumps({"jsonrpc": "2.0", **record}, ensure_ascii=False).encode("utf-8")
        frame = f"Content-Length: {len(body)}\r\nContent-Type: application/vscode-jsonrpc; charset=utf-8\r\n\r\n".encode() + body
        outgoing.write(frame[:16])
        outgoing.flush()
        outgoing.write(frame[16:])
        outgoing.flush()

    initialize = receive()
    assert initialize["method"] == "initialize" and initialize["params"]["rootUri"] == Path.cwd().as_uri()
    td_caps = initialize["params"]["capabilities"]["textDocument"]
    assert td_caps.get("publishDiagnostics") == {}
    assert td_caps.get("diagnostic") == {}
    if mode == "oversized":
        outgoing.write(b"Content-Length: 99999999\r\n\r\n")
        outgoing.flush()
        time.sleep(10)
        return
    if mode == "bad-json":
        outgoing.write(b"Content-Length: 2\r\n\r\n!!")
        outgoing.flush()
        time.sleep(10)
        return
    if mode == "stall":
        Path("server.pid").write_text(str(os.getpid()))
        time.sleep(10)
        return
    caps = {}
    if mode == "pull":
        caps["diagnosticProvider"] = {"interFileDependencies": False, "workspaceDiagnostics": False}
    if mode == "utf8":
        caps["positionEncoding"] = "utf-8"
    send(id=initialize["id"], result={"capabilities": caps})
    if mode == "blocked-write":
        time.sleep(10)
        return
    if mode == "chatty":
        initialized = receive()
        assert initialized["method"] == "initialized"
        # Flood stdout with 40 notifications (> 64 KiB pipe buffer and > old queue size 8)
        # BEFORE reading the large didOpen so any bidirectional pipe deadlock triggers.
        for idx in range(40):
            send(method="window/logMessage", params={"type": 3, "message": f"log-{idx}-" + ("z" * 4096)})
    while True:
        message = receive()
        method = message.get("method")
        params = message.get("params") or {}
        events.append(method or message.get("id"))
        if method == "textDocument/didOpen":
            uri = params["textDocument"]["uri"]
            assert params["textDocument"]["languageId"] == "python"
            assert "é😀" in params["textDocument"]["text"]
            send(id="config", method="workspace/configuration", params={"items": [{}, {}]})
            send(id="reg", method="client/registerCapability", params={"registrations": []})
            send(id="edit", method="workspace/applyEdit", params={"edit": {}})
            if mode == "uri-variant":
                # Use localhost netloc, redundant /./ segment, and lowercase percent encoding.
                variant = uri.replace("file:///", "file://localhost/./", 1).replace("%20", "%20").lower()
                # Preserve filesystem case on case-sensitive Linux while varying encoding/netloc/path.
                variant = uri.replace("file:///", "file://localhost/./", 1).replace("%C3%A9", "%c3%a9")
                send(method="textDocument/publishDiagnostics", params={"uri": variant, "version": 1,
                                                                       "diagnostics": [{"message": "canonical"}]})
            elif mode != "pull":
                send(method="textDocument/publishDiagnostics", params={"uri": uri, "version": 2,
                                                                       "diagnostics": [{"message": "stale"}]})
                send(method="textDocument/publishDiagnostics", params={"uri": uri, "version": 1,
                                                                       "diagnostics": [{"message": "é😀"}]})
        elif message.get("id") == "config":
            assert message["result"] == [None, None]
        elif message.get("id") == "reg":
            assert "error" not in message and message["result"] is None
        elif message.get("id") == "edit":
            assert message["result"]["applied"] is False
        elif method == "textDocument/diagnostic":
            send(id=message["id"], result={"kind": "full", "items": [{"message": "pulled"}]})
        elif method == "textDocument/rename":
            changes = {uri: [{"newText": params["newName"], "range": params["position"]}]}
            send(id=message["id"], result={"changes": changes})
        elif method == "textDocument/references":
            send(id=message["id"], result=[params["position"], params["context"]])
        elif method == "textDocument/definition":
            if mode == "reject":
                send(id=message["id"], error={"code": -32601, "message": "definition unsupported"})
            else:
                send(id=message["id"], result=params["position"])
        elif method == "textDocument/typeDefinition":
            send(id=message["id"], result={"uri": uri, "start": params["position"]})
        elif method == "textDocument/hover":
            send(id=message["id"], result={"contents": "Éngine", "start": params["position"]})
        elif method == "textDocument/documentSymbol":
            send(id=message["id"], result=[{"name": "é😀"}])
        elif method == "shutdown":
            send(id=message["id"], result=None)
        elif method == "exit":
            Path("events.json").write_text(json.dumps(events))
            return


class LSPTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        home = self.root / "home"
        home.mkdir()
        env = patch.dict(os.environ, {"HOME": str(home), "XDG_CACHE_HOME": str(home / "cache")})
        env.start()
        self.addCleanup(env.stop)
        self.source = self.root / "sample with spaces.py"
        self.source.write_text("é😀abc\n", encoding="utf-8")

    def fake(self, mode, action, **kwargs):
        return lsp.query(self.root, [sys.executable, str(TEST), "--fake-lsp", mode],
                         action, self.source, **kwargs)

    def test_protocol_actions_and_shutdown(self):
        definition = self.fake("normal", "definition", line=1, column=3)
        self.assertEqual(definition["positionEncoding"], "utf-16")
        self.assertEqual(definition["result"], {"line": 0, "character": 3})
        self.assertIn("sample%20with%20spaces.py", definition["uri"])
        type_definition = self.fake("normal", "type-definition", line=1, column=3)
        self.assertEqual(type_definition["result"], {"uri": definition["uri"], "start": definition["result"]})
        hover = self.fake("normal", "hover", line=1, column=3)
        self.assertEqual(hover["result"], {"contents": "Éngine", "start": definition["result"]})
        references = self.fake("utf8", "references", line=1, column=3)
        self.assertEqual(references["result"], [{"line": 0, "character": 6}, {"includeDeclaration": True}])
        self.assertEqual(self.fake("normal", "symbols")["result"], [{"name": "é😀"}])
        rename = self.fake("normal", "rename", line=1, column=3, new_name="updated")
        self.assertEqual(rename["result"]["changes"][rename["uri"]][0]["newText"], "updated")
        self.assertEqual(self.source.read_text(encoding="utf-8"), "é😀abc\n")
        events = json.loads((self.root / "events.json").read_text())
        self.assertIn("config", events)
        self.assertIn("reg", events)
        self.assertIn("edit", events)
        self.assertEqual(events[-3:], ["textDocument/didClose", "shutdown", "exit"])

    def test_push_and_pull_diagnostics(self):
        self.assertEqual(self.fake("normal", "diagnostics")["result"]["items"], [{"message": "é😀"}])
        self.assertEqual(self.fake("pull", "diagnostics")["result"]["items"], [{"message": "pulled"}])

    def test_canonical_file_uri_matching(self):
        utf_file = self.root / "café space.py"
        utf_file.write_text("é😀abc\n", encoding="utf-8")
        result = lsp.query(self.root, [sys.executable, str(TEST), "--fake-lsp", "uri-variant"],
                           "diagnostics", utf_file)
        self.assertEqual(result["result"]["items"], [{"message": "canonical"}])
        self.assertEqual(
            lsp._canonical_uri(utf_file.as_uri()),
            lsp._canonical_uri(utf_file.as_uri().replace("file:///", "file://localhost/./", 1).replace("%C3%A9", "%c3%a9")),
        )
        self.assertEqual(lsp._canonical_uri("untitled:1"), "untitled:1")
        self.assertIsNone(lsp._canonical_uri(None))

    def test_no_bidirectional_pipe_deadlock_with_chatty_server(self):
        self.source.write_text("é😀\n" + ("x" * 300000), encoding="utf-8")
        start = time.monotonic()
        result = self.fake("chatty", "symbols", timeout=5)
        self.assertEqual(result["result"], [{"name": "é😀"}])
        self.assertLess(time.monotonic() - start, 4)

    def test_close_skips_killpg_after_clean_exit_and_ignores_killpg_errors(self):
        if os.name == "posix":
            with patch("indiecode.lsp.os.killpg", side_effect=AssertionError("killpg called after clean exit")):
                self.assertEqual(self.fake("normal", "symbols")["result"], [{"name": "é😀"}])
            # When killpg fails with PermissionError on a stalled server, close() must not mask
            # the LSPError and must still close stdin/stdout pipes.
            real_killpg = os.killpg
            closed_clients = []
            real_close = lsp._Client.close

            def record_close(client):
                closed_clients.append(client)
                return real_close(client)

            def perm_err(pid, sig):
                real_killpg(pid, sig)
                raise PermissionError("simulated")

            with patch("indiecode.lsp.os.killpg", side_effect=perm_err), \
                 patch.object(lsp._Client, "close", record_close):
                with self.assertRaisesRegex(lsp.LSPError, "timed out"):
                    self.fake("stall", "symbols", timeout=0.3)
            self.assertEqual(len(closed_clients), 1)
            self.assertTrue(closed_clients[0].process.stdin.closed)
            self.assertTrue(closed_clients[0].process.stdout.closed)

    def test_rejects_invalid_documents_and_positions_before_starting(self):
        with self.assertRaisesRegex(ValueError, "outside the document"):
            lsp.query(self.root, ["nonexistent"], "definition", self.source, line=1, column=100)
        with self.assertRaisesRegex(ValueError, "inside the workspace"):
            lsp.query(self.root, ["nonexistent"], "symbols", TEST)
        with self.assertRaisesRegex(ValueError, "explicit language server"):
            lsp.query(self.root, [], "symbols", self.source)

    def test_bounds_failures_and_reaps_stalled_server(self):
        with self.assertRaisesRegex(lsp.LSPError, "exceeds the size limit"):
            self.fake("oversized", "symbols")
        with self.assertRaisesRegex(lsp.LSPError, "Invalid JSON"):
            self.fake("bad-json", "symbols")
        with self.assertRaisesRegex(lsp.LSPError, "definition unsupported"):
            self.fake("reject", "definition", line=1, column=3)
        start = time.monotonic()
        with self.assertRaisesRegex(lsp.LSPError, "timed out"):
            self.fake("stall", "symbols", timeout=0.5)
        self.assertLess(time.monotonic() - start, 2)
        if os.name == "posix":
            pid = int((self.root / "server.pid").read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        self.source.write_text("é😀" + "x" * 200000, encoding="utf-8")
        start = time.monotonic()
        with self.assertRaisesRegex(lsp.LSPError, "write timed out"):
            self.fake("blocked-write", "symbols", timeout=0.5)
        self.assertLess(time.monotonic() - start, 2)

    def test_uses_strict_bounded_framing(self):
        duplicate = io.BytesIO(b"Content-Length: 1\r\nContent-Length: 2\r\n\r\nxx")
        with self.assertRaisesRegex(lsp.LSPError, "Invalid Content-Length"):
            next(lsp._read_frames(duplicate))
        with self.assertRaisesRegex(lsp.LSPError, "header exceeds"):
            next(lsp._read_frames(io.BytesIO(b"x" * (lsp._MAX_HEADER + 1))))

    @unittest.skipUnless(shutil.which("clangd"), "clangd is not installed")
    def test_clangd_smoke(self):
        command = [shutil.which("clangd"), "--background-index=false", "--enable-config=false"]
        source = self.root / "main.cpp"
        text = "int value() { return 7; }\nint main() { return value(); }\n"
        source.write_text(text)
        definition = lsp.query(self.root, command, "definition", source, line=2, column=21)["result"]
        self.assertEqual(definition[0]["range"]["start"], {"line": 0, "character": 4})
        references = lsp.query(self.root, command, "references", source, line=2, column=21)["result"]
        self.assertEqual({row["range"]["start"]["line"] for row in references}, {0, 1})
        symbols = lsp.query(self.root, command, "symbols", source)["result"]
        self.assertEqual({row["name"] for row in symbols}, {"main", "value"})
        rename = lsp.query(self.root, command, "rename", source, line=2, column=21,
                           new_name="answer")["result"]
        edits = rename.get("changes", {}).get(source.as_uri())
        if edits is None:
            edits = rename["documentChanges"][0]["edits"]
        self.assertEqual([row["newText"] for row in edits], ["answer", "answer"])
        self.assertEqual(source.read_text(), text)
        source.write_text("int main() { return missing; }\n")
        diagnostics = lsp.query(self.root, command, "diagnostics", source)["result"]["items"]
        self.assertTrue(any("missing" in item["message"] for item in diagnostics))


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--fake-lsp":
        fake_server(sys.argv[2])
    else:
        unittest.main()
