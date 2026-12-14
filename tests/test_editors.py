"""Editor RPC smoke tests against the source CLI and an offline model fixture."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fake_openai import FakeOpenAI


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from indiecode import core, rpc
from indiecode.state import STATE
NODE = shutil.which("node")
NVIM = shutil.which("nvim")
JS_SMOKE = r"""
const assert = require('node:assert/strict');
const { once } = require('node:events');
const [source, executable, cwd] = process.argv.slice(1);
const { Connection } = require(source);
(async () => {
  let client = new Connection(executable, cwd);
  try {
    const ready = await client.ready;
    let streamed = '';
    client.on('event', event => { if (event.type === 'content_delta') streamed += event.text; });
    const result = await client.request('prompt', { text: 'Say hello' });
    assert.equal(result.result, 'fake answer');
    assert.equal(streamed, 'fake answer');
    assert.equal((await client.request('status')).active, null);
    const active = client.request('prompt', { text: 'Hold for cancellation' });
    await new Promise(resolve => setImmediate(resolve));
    assert.notEqual(client.active, null);
    assert.equal((await client.control('steer', 'Focus on the tests')).type, 'ack');
    assert.equal((await client.control('abort')).type, 'ack');
    assert.equal((await active).type, 'aborted');
    const closed = once(client, 'closed');
    client.terminate();
    await closed;
    client = new Connection(executable, cwd, { resume: ready.session_id });
    assert.equal((await client.ready).session_id, ready.session_id);
    assert.equal((await client.request('prompt', { text: '2+2' })).result, 'Four');
  } finally {
    client.terminate();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
JS_REGRESSIONS = r"""
const assert = require('node:assert/strict');
const Module = require('node:module');
const path = require('node:path');
const [rpcPath, extPath, cwd, argvEcho] = process.argv.slice(1);
const { Connection } = require(rpcPath);

let unhandled = null;
process.on('unhandledRejection', err => { unhandled = err; });

(async () => {
  // 1. Reject invalid resume IDs before spawning (flag injection / whitespace / length).
  for (const bad of ['--yolo', '-r', 'a b', 'id\n--yolo', '', '.hidden', '../escape', 'a'.repeat(129)]) {
    assert.throws(() => new Connection(argvEcho, cwd, { resume: bad }), /Invalid Indiecode session ID/);
  }

  // 2. Valid resume ID is passed as single --resume=<id> argument.
  const echoClient = new Connection(argvEcho, cwd, { resume: 'session_123.abc-9' });
  const echoReady = await echoClient.ready;
  assert.ok(echoReady.argv.includes('--resume=session_123.abc-9'), JSON.stringify(echoReady.argv));
  assert.ok(!echoReady.argv.includes('--resume'), JSON.stringify(echoReady.argv));
  echoClient.terminate();

  // 3. Early spawn failure does not emit unhandledRejection before caller awaits ready.
  const missing = new Connection(path.join(cwd, 'definitely-missing-ic-bin'), cwd);
  await new Promise(resolve => setTimeout(resolve, 150));
  assert.equal(unhandled, null);
  await assert.rejects(missing.ready, /ENOENT/);

  // 4. extension.js: resume allows replacing failed/disposed session, and non-streamed reply prints cleanly.
  const commands = new Map();
  let outputText = '';
  const inputQueue = [];
  const errors = [];
  const folder = { name: 'ws', uri: { fsPath: cwd, toString: () => `file://${cwd}` } };
  const fakeVscode = {
    window: {
      activeTextEditor: null,
      createOutputChannel: () => ({
        append: s => { outputText += s; },
        appendLine: s => { outputText += `${s}\n`; },
        show: () => {},
        dispose: () => {},
      }),
      showInputBox: async () => inputQueue.shift(),
      showErrorMessage: msg => { errors.push(msg); },
    },
    workspace: {
      isTrusted: true,
      workspaceFolders: [folder],
      getWorkspaceFolder: () => folder,
      getConfiguration: () => ({
        get: (key, fallback) => (key === 'executable' ? argvEcho : fallback),
      }),
      onDidChangeWorkspaceFolders: () => ({ dispose: () => {} }),
    },
    commands: {
      registerCommand: (name, fn) => {
        commands.set(name, fn);
        return { dispose: () => {} };
      },
    },
  };
  const origLoad = Module._load;
  Module._load = function(request, parent, isMain) {
    if (request === 'vscode') return fakeVscode;
    return origLoad.apply(this, arguments);
  };
  const { activate } = require(extPath);
  const subscriptions = [];
  activate({ subscriptions });

  // Non-streamed reply (and tool_call resetting streamed) must print reply.result cleanly.
  inputQueue.push('non-streamed after tool');
  await commands.get('indiecode.prompt')();
  assert.equal(errors.length, 0, JSON.stringify(errors));
  assert.ok(outputText.includes('[tool read]'), outputText);
  assert.ok(outputText.includes('FINAL_NON_STREAMED'), outputText);
  assert.ok(outputText.includes('[done]'), outputText);

  // Resume is blocked while healthy session is active.
  await commands.get('indiecode.resume')();
  assert.equal(errors.length, 1);
  assert.match(errors[0], /Close the current session/);

  // Simulate session failure while still in sessions map (before 'closed' fires), then resume succeeds.
  errors.length = 0;
  inputQueue.push('fail-now');
  await commands.get('indiecode.prompt')();
  // Session failed and should now allow resume even if still present.
  errors.length = 0;
  inputQueue.push('resumed_99');
  await commands.get('indiecode.resume')();
  assert.equal(errors.length, 0, JSON.stringify(errors));
  assert.ok(outputText.includes('[resumed '), outputText);

  for (const sub of subscriptions) sub.dispose?.();
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
LUA_SMOKE = r"""
vim.opt.rtp:append(vim.env.INDIE_TEST_EDITOR)
require('indiecode').setup({ executable = vim.env.INDIE_TEST_EXECUTABLE })
local function output_buf()
  for _, buffer in ipairs(vim.api.nvim_list_bufs()) do
    if vim.bo[buffer].filetype == 'markdown' then return buffer end
  end
  return nil
end
local function output_contains(needle)
  local buffer = output_buf()
  if not buffer then return false end
  local text = table.concat(vim.api.nvim_buf_get_lines(buffer, 0, -1, false), '\n')
  return text:find(needle, 1, true) ~= nil
end
-- Invalid resume ID must be rejected without starting a session.
vim.cmd('IndiecodeResume --yolo')
assert(output_buf() == nil, 'invalid resume should not open a session')
vim.cmd('IndiecodePrompt 2+2')
assert(vim.wait(5000, function() return output_contains('[done]') end), 'missing completed prompt')
assert(output_contains('Four'), 'missing prompt response')
-- Deleting the output buffer via :bd! and invoking status must recreate it cleanly.
vim.api.nvim_buf_delete(output_buf(), { force = true })
vim.cmd('IndiecodeStatus')
assert(vim.wait(5000, function() return output_contains('idle') end), 'missing idle status after :bd!')
vim.cmd('IndiecodePrompt Hold for cancellation')
vim.cmd('IndiecodeSteer Focus on the tests')
vim.cmd('IndiecodeAbort')
assert(vim.wait(5000, function() return output_contains('[aborted]') end), 'missing abort result')
vim.cmd('IndiecodeClose')
"""


class EditorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.work = self.home / "work space"
        self.work.mkdir()
        self.launcher = self.home / "ic-test"
        self.launcher.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(ROOT)!r})\n"
                                 "from indiecode import main\nmain()\n")
        self.launcher.chmod(0o700)
        fake = FakeOpenAI()
        handler = fake.server.RequestHandlerClass

        class SlowHandler(handler):
            def do_POST(self):
                time.sleep(0.2)
                try:
                    return super().do_POST()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        fake.server.RequestHandlerClass = SlowHandler
        fake.start()
        self.addCleanup(fake.close)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("INDIECODE_", "HARNESS_")) and not key.endswith("_API_KEY")}
        self.env.update(HOME=str(self.home), XDG_STATE_HOME=str(self.home / "xdg-state"),
                        XDG_CACHE_HOME=str(self.home / "xdg-cache"), XDG_CONFIG_HOME=str(self.home / "xdg-config"),
                        INDIECODE_HOME=str(self.home / "state"), INDIECODE_BASE_URL=fake.base_url,
                        INDIECODE_API_KEY="test-editor-key", INDIECODE_MODEL="fake-model",
                        INDIECODE_CONTEXT_TOKENS="8192", NO_PROXY="localhost,127.0.0.1", no_proxy="localhost,127.0.0.1")

    def run_editor(self, *args):
        result = subprocess.run(args, cwd=self.work, capture_output=True, env=self.env, timeout=20, text=True)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        return result

    @unittest.skipUnless(NODE and os.name == "posix", "Node.js and a POSIX executable launcher required")
    def test_vscode_rpc_transport(self):
        self.run_editor(NODE, "--check", str(ROOT / "editors/vscode/extension.js"))
        self.run_editor(NODE, "-e", JS_SMOKE, str(ROOT / "editors/vscode/rpc.js"), str(self.launcher), str(self.work))
        mock_rpc = self.home / "mock-rpc"
        mock_rpc.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "print(json.dumps({'id': None, 'type': 'ready', 'protocol': 1, 'session_id': 'sess1', 'argv': sys.argv[1:]}), flush=True)\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    if msg.get('method') == 'prompt':\n"
            "        if msg.get('text') == 'fail-now':\n"
            "            print('x' * (8 * 1024 * 1024 + 10), flush=True)\n"
            "            sys.exit(1)\n"
            "        print(json.dumps({'id': msg['id'], 'type': 'started'}), flush=True)\n"
            "        print(json.dumps({'id': msg['id'], 'type': 'event', 'event': {'type': 'content_delta', 'text': 'first round'}}), flush=True)\n"
            "        print(json.dumps({'id': msg['id'], 'type': 'event', 'event': {'type': 'tool_call', 'name': 'read'}}), flush=True)\n"
            "        print(json.dumps({'id': msg['id'], 'type': 'done', 'result': 'FINAL_NON_STREAMED'}), flush=True)\n"
        )
        mock_rpc.chmod(0o700)
        self.run_editor(
            NODE, "-e", JS_REGRESSIONS,
            str(ROOT / "editors/vscode/rpc.js"),
            str(ROOT / "editors/vscode/extension.js"),
            str(self.work),
            str(mock_rpc),
        )

    @unittest.skipUnless(NVIM and os.name == "posix", "Neovim and a POSIX executable launcher required")
    def test_neovim_headless_commands(self):
        version = self.run_editor(NVIM, "--version").stdout.splitlines()[0].split()[1].lstrip("v")
        if tuple(map(int, version.split("-")[0].split(".")[:2])) < (0, 10):
            self.skipTest("Neovim 0.10 or newer required")
        script = self.home / "smoke.lua"
        script.write_text(LUA_SMOKE)
        self.env.update(INDIE_TEST_EDITOR=str(ROOT / "editors/neovim"), INDIE_TEST_EXECUTABLE=str(self.launcher))
        self.run_editor(NVIM, "--headless", "-u", "NONE", "-l", str(script))


class DummySession:
    def __init__(self, path):
        self.path = path
        self.messages = []
        self.records = []
        self.blocked = False
        self.closed = False

    def append(self, record):
        self.records.append(record)

    def close(self):
        self.closed = True


class RPCTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.session = DummySession(Path(tmp.name) / "sess_test.jsonl")

    def test_eof_with_broken_stdout_aborts_active_turn_before_join(self):
        conn = rpc.Connection(self.session)
        started = threading.Event()
        aborted_inside = threading.Event()

        def slow_turn(messages, session, steering_q=None, abort_evt=None):
            started.set()
            if abort_evt.wait(timeout=3):
                aborted_inside.set()
            return "finished"

        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        wstdout = os.fdopen(out_w, "w", encoding="utf-8", buffering=1)
        try:
            with os.fdopen(in_r, "rb", buffering=0) as rstream, \
                 patch.object(core, "run_turn", side_effect=slow_turn), \
                 patch("sys.stdout", wstdout):
                def disconnect():
                    os.write(in_w, b'{"id": 1, "method": "prompt", "text": "work"}\n')
                    started.wait(timeout=2)
                    # Simulate crashed editor: both stdin and stdout pipes disconnect.
                    os.close(out_r)
                    os.close(in_w)

                feeder = threading.Thread(target=disconnect)
                feeder.start()
                t0 = time.monotonic()
                conn.serve(rstream)
                elapsed = time.monotonic() - t0
                feeder.join(timeout=2)
        finally:
            try:
                wstdout.close()
            except BrokenPipeError:
                pass

        self.assertTrue(aborted_inside.is_set())
        self.assertTrue(conn.abort.is_set())
        self.assertLess(elapsed, 2.0)

    def test_send_broken_pipe_sets_abort_without_crashing(self):
        conn = rpc.Connection(self.session)
        with patch("builtins.print", side_effect=BrokenPipeError("pipe closed")):
            conn.send(1, type="done", result="ok")
        self.assertTrue(conn.abort.is_set())

    def test_serve_stdio_saves_and_restores_json_mode(self):
        STATE.JSON_MODE = False
        seen = []

        def fake_serve(self_conn, stream):
            seen.append(STATE.JSON_MODE)

        with patch.object(rpc.Connection, "serve", fake_serve):
            rpc.serve_stdio(self.session)
        self.assertEqual(seen, [True])
        self.assertFalse(STATE.JSON_MODE)
        self.assertTrue(self.session.closed)

    def test_turn_checks_abort_before_append_and_maps_budget_error(self):
        conn = rpc.Connection(self.session)
        conn.active = 1
        conn.abort.set()
        buf = io.StringIO()
        with patch.object(core, "run_turn", side_effect=AssertionError("should not run")), \
             patch("sys.stdout", buf):
            conn.turn(1, "hello")
        self.assertEqual(self.session.messages, [])
        self.assertEqual(self.session.records, [])
        self.assertEqual(json.loads(buf.getvalue()), {"id": 1, "type": "aborted"})

        conn2 = rpc.Connection(self.session)
        conn2.active = 2
        buf2 = io.StringIO()
        with patch.object(core, "run_turn", side_effect=core.workflows.BudgetError("limit hit")), \
             patch("sys.stdout", buf2):
            conn2.turn(2, "hello")
        packet = json.loads(buf2.getvalue())
        self.assertEqual(packet["type"], "error")
        self.assertEqual(packet["reason"], "budget")
        self.assertIn("limit hit", packet["error"])

    def test_dispatch_resets_active_if_thread_start_raises(self):
        conn = rpc.Connection(self.session)
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("thread limit")):
            with self.assertRaisesRegex(RuntimeError, "thread limit"):
                conn.dispatch({"id": 7, "method": "prompt", "text": "hello"})
        self.assertIsNone(conn.active)
        self.assertIsNone(conn.thread)


if __name__ == "__main__":
    unittest.main()
