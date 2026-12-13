"""Editor RPC smoke tests against the source CLI and an offline model fixture."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from fake_openai import FakeOpenAI


ROOT = Path(__file__).resolve().parents[1]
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
LUA_SMOKE = r"""
vim.opt.rtp:append(vim.env.INDIE_TEST_EDITOR)
require('indiecode').setup({ executable = vim.env.INDIE_TEST_EXECUTABLE })
local function output_contains(needle)
  for _, buffer in ipairs(vim.api.nvim_list_bufs()) do
    if vim.bo[buffer].filetype == 'markdown' then
      local text = table.concat(vim.api.nvim_buf_get_lines(buffer, 0, -1, false), '\n')
      if text:find(needle, 1, true) then return true end
    end
  end
  return false
end
vim.cmd('IndiecodePrompt 2+2')
assert(vim.wait(5000, function() return output_contains('[done]') end), 'missing completed prompt')
assert(output_contains('Four'), 'missing prompt response')
vim.cmd('IndiecodeStatus')
assert(vim.wait(5000, function() return output_contains('idle') end), 'missing idle status')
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

    @unittest.skipUnless(NVIM and os.name == "posix", "Neovim and a POSIX executable launcher required")
    def test_neovim_headless_commands(self):
        version = self.run_editor(NVIM, "--version").stdout.splitlines()[0].split()[1].lstrip("v")
        if tuple(map(int, version.split("-")[0].split(".")[:2])) < (0, 10):
            self.skipTest("Neovim 0.10 or newer required")
        script = self.home / "smoke.lua"
        script.write_text(LUA_SMOKE)
        self.env.update(INDIE_TEST_EDITOR=str(ROOT / "editors/neovim"), INDIE_TEST_EXECUTABLE=str(self.launcher))
        self.run_editor(NVIM, "--headless", "-u", "NONE", "-l", str(script))


if __name__ == "__main__":
    unittest.main()
