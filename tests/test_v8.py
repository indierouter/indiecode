"""v8 workflows with local fixtures and disposable workspaces."""
import json
import os
from pathlib import Path
import pty
import re
import select
import subprocess
import sys
import tempfile
import time
import unittest

from fake_openai import FakeOpenAI

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class Workflows(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "state"
        self.work = self.root / "workspace"
        self.work.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("INDIECODE_", "HARNESS_"))}
        self.env.update(HOME=str(self.root), INDIECODE_HOME=str(self.home),
                        INDIECODE_CONTEXT_TOKENS="8192", INDIECODE_MODEL="fake-model")
        self.ic = [sys.executable, str(ROOT / "ic")]

    def run_cli(self, *argv, code=0, data=""):
        p = subprocess.run([*self.ic, *argv, "--json"], env=self.env, cwd=self.work,
                           input=data, capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        return [json.loads(line) for line in p.stdout.splitlines()]

    def test_libedit_migration_scrubs_provider_history(self):
        from indiecode.commands import _read_history_lines
        path = self.root / "history"
        path.write_text("_HiStOrY_V2_\nsaved\\040prompt\n/providers\\040key\\040tester\\040private\n")
        self.assertEqual(_read_history_lines(path), ["saved prompt\n"])
        self.assertEqual(path.read_text(), "saved prompt\n")

    def test_trusted_verify_gate_and_precedence(self):
        cfg = self.work / ".indiecode" / "config.json"
        cfg.parent.mkdir()
        cfg.write_text(json.dumps({"verify_cmd": "touch checked && exit 9", "verify_timeout": 2}))
        marker = self.work / "checked"
        with FakeOpenAI() as fake:
            self.env["INDIECODE_BASE_URL"] = fake.base_url
            for args in [[], ["--trust", "--no-extensions"], ["--trust", "--plan"],
                         ["--trust", "--verify", "true"]]:
                self.assertEqual(self.run_cli(*args, "hello")[-1]["type"], "done")
                self.assertFalse(marker.exists())
            events = self.run_cli("--trust", "hello", code=4)
            self.assertTrue(marker.is_file())
            self.assertEqual(events[-1]["reason"], "verification_failed")
            self.assertEqual(next(e["exit_code"] for e in events if e["type"] == "verification"), 9)
            cfg.write_text('{"verify_cmd": "true", "verify_timeout": 0}')
            self.assertFalse(self.run_cli("doctor", code=1)[0]["ok"])
            self.assertIn("verify_timeout", self.run_cli("--trust", "hello", code=1)[-1]["error"])

    def test_trust_hash_and_verify_command_are_pinned(self):
        cfg = self.work / ".indiecode" / "config.json"
        cfg.parent.mkdir()
        cfg.write_text('{"verify_cmd": "touch original"}')
        import indiecode as h
        from unittest.mock import patch
        with patch.multiple(h.STATE, CWD=self.work, TRUST_STORE={}, TRUST_FILE=self.root / "trust.json",
                            SESSION_TRUST=False, MODE="edit", PERMISSIONS={}):
            h.set_trusted(self.work, True)
            gate = h.core.operations.project_verification()
            approved = h.project_resource_hashes(self.work)[".indiecode/config.json"]
            cfg.write_text('{"verify_cmd": "touch changed"}')
            self.assertEqual(gate, ("touch original", 300))
            self.assertIsNone(h.core.operations.project_verification())
            with patch.multiple(h.STATE, SESSION_TRUST=True, SESSION_CONFIG_HASH=approved):
                with self.assertRaises(PermissionError):
                    h.core.operations.project_verification()

    def test_change_preview_and_denials(self):
        args = ["change", "--apply", "touch applied", "--check", "true", "--rollback", "true"]
        self.assertEqual(self.run_cli(*args)[0]["type"], "change_plan")
        self.assertFalse((self.work / "applied").exists())
        for mode in ("edit", "plan", "yolo"):
            p = subprocess.run([*self.ic, *args, "--execute"], env=dict(self.env, INDIECODE_MODE=mode),
                               cwd=self.work, input="yes\n", capture_output=True, text=True, timeout=8)
            self.assertEqual(p.returncode, 3)
            self.assertFalse((self.work / "applied").exists())

    def change(self, check, rollback, expected, apply="touch applied", approve=True):
        master, slave = pty.openpty()
        try:
            proc = subprocess.Popen([*self.ic, "change", "--apply", apply, "--check", check,
                                     "--rollback", rollback, "--execute"], env=self.env,
                                    cwd=self.work, stdin=slave, stderr=slave, stdout=slave)
            try:
                buf = b""
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline and proc.poll() is None:
                    if select.select([master], [], [], 0.1)[0]:
                        buf += os.read(master, 4096)
                        phrase = re.search(rb"Type (apply [0-9a-f]{12}) to approve", buf)
                        if phrase:
                            os.write(master, (phrase[1] if approve else b"no") + b"\n")
                            break
                self.assertEqual(proc.wait(5), expected, buf)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        finally:
            os.close(slave)
            os.close(master)

    def test_operator_change_and_rollback(self):
        self.change("false", "touch undone", 3, approve=False)
        self.assertFalse((self.work / "applied").exists())
        self.change("test -e applied", "touch undone", 0)
        self.assertFalse((self.work / "undone").exists())
        self.change("false", "touch undone", 4)
        self.assertTrue((self.work / "undone").exists())
        self.change("touch skipped", "false", 5, apply="exit 9")
        self.assertFalse((self.work / "skipped").exists())
        receipts = list((self.home / "changes").glob("*.json"))
        self.assertEqual({json.loads(p.read_text())["status"] for p in receipts},
                         {"verified", "rolled_back", "rollback_failed"})
        self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in receipts))

    def test_rpc_piped_input_and_eof(self):
        (self.work / "hidden").write_text("unrelated")
        with FakeOpenAI() as fake:
            self.env["INDIECODE_BASE_URL"] = fake.base_url
            data = 'bad\n{"id":1,"method":"prompt","text":"read @hidden"}\n'
            events = self.run_cli("--rpc", data=data)
            self.assertEqual(events[0]["type"], "ready")
            self.assertEqual(events[1]["reason"], "invalid_json")
            self.assertEqual(events[-1], {"id": 1, "type": "done", "result": "fake answer"})
            self.assertEqual(fake.requests[0]["messages"][-1]["content"], "read @hidden")

    def test_rpc_abort_and_recover(self):
        with FakeOpenAI() as fake:
            self.env["INDIECODE_BASE_URL"] = fake.base_url
            proc = subprocess.Popen([*self.ic, "--rpc"], env=self.env, cwd=self.work,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
            def send(uid, method, **fields):
                proc.stdin.write((json.dumps(dict(id=uid, method=method, **fields)) + "\n").encode())

            def until(uid, kind, event=None):
                for _ in range(40):
                    self.assertTrue(select.select([proc.stdout], [], [], 6)[0], (uid, kind))
                    packet = json.loads(proc.stdout.readline())
                    if packet.get("id") == uid and packet["type"] == kind:
                        if not event or packet["event"]["type"] == event:
                            return packet
                self.fail("response missing")

            try:
                session = until(None, "ready")["session_id"]
                send(1, "prompt", text="sleep 30")
                until(1, "event", "tool_call")
                send(2, "prompt", text="ignore")
                self.assertEqual(until(2, "error")["reason"], "busy")
                send(3, "steer", target=1, text="new request")
                until(3, "ack")
                send(4, "abort", target=9)
                self.assertEqual(until(4, "error")["reason"], "invalid_target")
                send(5, "abort", target=1)
                until(5, "ack")
                until(1, "aborted")
                send(6, "status")
                self.assertEqual(until(6, "status")["session_id"], session)
                send(7, "prompt", text="What is 2+2?")
                self.assertEqual(until(7, "done")["result"], "Four")
                send(8, "close")
                until(8, "closed")
                self.assertEqual(proc.wait(4), 0)
            finally:
                proc.stdin.close()
                proc.stdout.close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            self.assertFalse(list((self.home / "sessions").glob("*.lock")))


if __name__ == "__main__":
    unittest.main()
