"""Regression tests for offline commands, tool boundaries and automation outcomes."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from fake_openai import FakeOpenAI

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import indiecode as h


class CliTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.home = self.root / "home"
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("HARNESS_", "INDIECODE_"))}
        self.env.update(HOME=str(self.root), INDIECODE_HOME=str(self.home),
                        INDIECODE_MODEL="fake-model", INDIECODE_API_KEY="test-provider-key")

    def cli(self, *args, stdin="", code=0, bundle=False):
        command = [str(ROOT / "harness.py")] if bundle else ["-m", "indiecode"]
        p = subprocess.run([sys.executable, *command, *args, "--json", "--cwd", str(self.workspace)],
                           input=stdin, text=True, env=self.env, cwd=ROOT, timeout=15, capture_output=True)
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        return [json.loads(line) for line in p.stdout.splitlines()]

    def test_local_commands_need_no_state_or_provider(self):
        self.assertTrue(self.cli("doctor")[0]["ok"])
        self.assertEqual(self.cli("inspect", "disk", bundle=True)[0]["disk"]["path"], str(self.workspace))
        self.assertFalse(self.home.exists())

    def test_doctor_validates_inputs_without_running_credential_commands(self):
        self.home.mkdir()
        path = self.home / "providers.json"
        marker = self.root / "executed"
        path.write_text(json.dumps({"local": {"base_url": "http://localhost:1",
                                              "default": True, "model": "example",
                                              "api_key_command": ["touch", str(marker)]}}))
        report, = self.cli("doctor")
        self.assertIn("@local:example", [c["detail"] for c in report["checks"]])
        self.assertFalse(marker.exists())
        for broken in ("{", '{"providers": []}', '{"bad": {}}'):
            path.write_text(broken)
            report, = self.cli("doctor", code=1)
            self.assertFalse(report["ok"])
        path.unlink()
        self.env["INDIECODE_MAX_ROUNDS"] = "invalid"
        self.assertFalse(self.cli("doctor", code=1)[0]["ok"])
        self.assertEqual(self.cli("run", "check", code=2)[0]["reason"], "configuration")

    def test_failed_services_are_explicit(self):
        self.assertNotIn("services", self.cli("inspect")[0])
        result = subprocess.CompletedProcess([], 0, "example.service loaded failed failed Example\n")
        with patch("indiecode.operations.subprocess.run", return_value=result) as run:
            data = h.core.operations.inspect_host("services")
            self.assertEqual(run.call_args.args[0][:2], ["systemctl", "--failed"])
            self.assertEqual(data["services"], {"failed_count": 1, "failed": ["example.service"]})

    def test_malformed_policy_does_not_grant_edit(self):
        self.home.mkdir()
        (self.home / "permissions.json").write_text('{"deny": "wrong type"}')
        self.assertFalse(self.cli("doctor", code=1)[0]["ok"])
        self.assertEqual(self.cli("run", "check", code=2)[0]["reason"], "configuration")
        self.cli("verify", "--command", "touch should-not-exist", code=3)
        self.assertFalse((self.workspace / "should-not-exist").exists())

    def test_standalone_verification(self):
        self.assertTrue(self.cli("verify", "--command", "test -d .")[-1]["ok"])
        event = self.cli("verify", "--command", "exit 7", code=4)[-1]
        self.assertFalse(event["ok"])
        self.assertEqual(event["exit_code"], 7)
        self.env["INDIECODE_MODE"] = "plan"
        self.cli("verify", "--command", "true", code=3)

    def test_json_multiline_resume_and_verification(self):
        with FakeOpenAI() as fake:
            self.env["INDIECODE_BASE_URL"] = fake.base_url
            events = self.cli(stdin="first\nsecond", bundle=True)
            self.assertEqual(fake.requests[0]["messages"][-1]["content"], "first\nsecond")
            session = next(e["session_id"] for e in events if e["type"] == "session")
            self.assertEqual(events[-1]["type"], "done")
            events = self.cli("run", "--resume", session, "--verify", "exit 1", "next", code=4)
            self.assertEqual(events[-1]["reason"], "verification_failed")
            self.assertNotIn("done", [e["type"] for e in events])
            self.assertEqual(fake.requests[-1]["messages"][-3]["content"], "first\nsecond")
            self.assertFalse(list((self.home / "sessions").glob("*.lock")))

    def test_review_staged_literal_patch_and_no_extensions(self):
        git = lambda *args: subprocess.run(["git", *args], cwd=self.workspace, check=True)
        git("init", "-q")
        (self.workspace / "local.txt").write_text("do not attach")
        (self.workspace / "sample").write_text("@local.txt")
        git("add", "sample")
        (self.workspace / "sample").write_text("unstaged")
        self.home.mkdir()
        (self.home / "hooks.json").write_text('{"on_user_prompt": [{"command": "exit 1"}]}')
        with FakeOpenAI() as fake:
            self.env["INDIECODE_BASE_URL"] = fake.base_url
            self.cli("review", "--staged")
            req = fake.requests[-1]
            content = req["messages"][-1]["content"]
            self.assertIn("+@local.txt", content)
            self.assertNotIn("do not attach", content)
            self.assertNotIn("unstaged", content)
            self.assertNotIn("bash", {t["function"]["name"] for t in req["tools"]})

    def test_prompt_file_round_limit_and_tool_ids(self):
        prompt = self.root / "prompt"
        prompt.write_text("run quick")
        with FakeOpenAI() as fake:
            self.env["INDIECODE_BASE_URL"] = fake.base_url
            events = self.cli("run", "--prompt-file", str(prompt), "--max-rounds", "1", code=6)
        self.assertEqual(events[-1]["reason"], "max_rounds")
        self.assertEqual([e["tool_call_id"] for e in events if e["type"] in ("tool_call", "tool_result")],
                         ["call_quick", "call_quick"])

    def test_empty_json_input_and_interrupt(self):
        self.assertEqual(self.cli(code=2)[0]["reason"], "invalid_prompt")
        out = io.StringIO()
        with patch.object(h.STATE, "JSON_MODE", True), patch.object(h.core, "_main", side_effect=KeyboardInterrupt), redirect_stdout(out):
            with self.assertRaises(SystemExit) as err:
                h.main(["--json", "question"])
        self.assertEqual(err.exception.code, 130)
        self.assertEqual(json.loads(out.getvalue())["type"], "aborted")


class RuntimeTests(unittest.TestCase):
    def test_profile_limits(self):
        with patch.dict(h.SUBAGENT_DEFS, {"reader": {"tools": ["read"], "max_rounds": 3}}):
            _, _, tools, rounds = h._resolve_subagent_config("reader", tools=["bash", "read"], max_rounds=50)
            self.assertEqual((tools, rounds), (["read"], 3))

    def test_worker_respects_server_flags(self):
        from indiecode.server import _worker_cmd
        with patch.multiple(h.STATE, NO_EXTENSIONS=True, CHECKPOINTS_ENABLED=False,
                            ACTIVE_MODEL_OVERRIDE="default-model"):
            cmd = _worker_cmd(None)
            self.assertIn("--no-extensions", cmd)
            self.assertIn("--no-checkpoint", cmd)
            self.assertIn("--model=default-model", cmd)
            self.assertIn("--model=explicit", _worker_cmd("explicit"))

    def test_literal_saved_rule_and_argument_shape(self):
        rule = h.suggested_allow_rule("bash", {"command": "echo [ab]*?"})
        self.assertTrue(h.permissions._rule_matches(rule, "bash", {"command": "echo [ab]*?"}))
        self.assertFalse(h.permissions._rule_matches(rule, "bash", {"command": "echo apples"}))
        for raw in ["null", "[]", "false", '"wrong"']:
            self.assertFalse(h._execute_one_tool_result("read", raw).ok)

    def test_compaction_pins_request_and_latest_tool(self):
        messages = [{"role": "system", "content": "system"},
                    {"role": "user", "content": "objective " * 200},
                    {"role": "assistant", "content": "old " * 200},
                    {"role": "assistant", "tool_calls": [{"id": "one", "function": {"name": "read"}}]},
                    {"role": "tool", "tool_call_id": "one", "content": "large " * 200}]
        with patch.object(h.STATE, "CONTEXT_TOKENS", 128), patch.object(h.providers, "chat", return_value=("summary", None, "")):
            result = h.maybe_compact(messages)
            self.assertEqual(result[-3:], [messages[1], *messages[-2:]])
            self.assertEqual(h.maybe_compact(messages[:2]), messages[:2])

    def test_codemode_spool_and_deadline(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(h.STATE, "SPOOL_DIR", Path(tmp)):
            caps = h.build_capabilities(reuse_mcp=[])
            result = h._execute_one_tool_result("codemode", json.dumps({"code": 'return "x"*60000'}), capabilities=caps)
            self.assertTrue(result.ok, result.text[:100])
            self.assertIn("full output saved", result.text)
            self.assertTrue(any(p.stat().st_size > 60000 for p in Path(tmp).iterdir()))
            start = time.monotonic()
            script = '# @options: {"timeout": 0.15}\nreturn tools.bash(command="sleep 5")'
            result = h._execute_one_tool_result("codemode", json.dumps({"code": script}), capabilities=caps)
            self.assertFalse(result.ok)
            self.assertIn("timed out", result.text)
            self.assertLess(time.monotonic() - start, 3)

    def test_verify_confirm_includes_redacted_command_and_filters_output(self):
        from indiecode import operations
        from indiecode.tools.common import ToolResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir(mode=0o700)
            work = root / "work"
            work.mkdir()
            pol = home / "policy.json"
            pol.write_text(json.dumps({"profiles": {"p": {
                "workspace": str(work), "redact_env": ["VERIFY_SECRET"],
            }}}))
            pol.chmod(0o600)
            seen_prompts = []

            def fake_confirm(prompt, rule=None):
                seen_prompts.append(prompt)
                return "no"

            with patch.multiple(h.STATE, HARNESS_HOME=home, CWD=work, MODE="edit", PERMISSIONS={},
                                JSON_MODE=False, TUI=None, RPC_SINK=None), \
                 patch.dict(os.environ, {"VERIFY_SECRET": "verify-env-secret"}), \
                 patch.object(h.permissions, "confirm", side_effect=fake_confirm):
                with self.assertRaises(PermissionError):
                    operations.verify("sudo echo password=cmdsecret \x1b[31mverify-env-secret\x1b[0m", 10)
            self.assertEqual(len(seen_prompts), 1)
            self.assertIn("sudo echo", seen_prompts[0])
            for leaked in ("cmdsecret", "verify-env-secret", "\x1b[31m"):
                self.assertNotIn(leaked, seen_prompts[0])

            fake_res = ToolResult.failure(
                "failed password=outpass verify-env-secret "
                "-----BEGIN PRIVATE KEY-----\npemdata\n-----END PRIVATE KEY-----",
                exit_code=2,
            )
            with patch.multiple(h.STATE, HARNESS_HOME=home, CWD=work, MODE="edit", PERMISSIONS={},
                                JSON_MODE=True, TUI=None, RPC_SINK=None), \
                 patch.dict(os.environ, {"VERIFY_SECRET": "verify-env-secret"}), \
                 patch.object(operations, "tool_bash", return_value=fake_res):
                out = io.StringIO()
                with redirect_stdout(out):
                    ok = operations.verify("true", 10)
                self.assertFalse(ok)
                event = json.loads(out.getvalue())
                detail = operations.verification_detail.get()
                for text in (event["output"], detail):
                    for leaked in ("outpass", "verify-env-secret", "pemdata"):
                        self.assertNotIn(leaked, text)

            with patch.multiple(h.STATE, HARNESS_HOME=home, CWD=work, MODE="edit", PERMISSIONS={},
                                JSON_MODE=False, TUI=None), \
                 patch.dict(os.environ, {"VERIFY_SECRET": "verify-env-secret"}), \
                 patch.object(operations, "tool_bash", return_value=fake_res):
                err = io.StringIO()
                with redirect_stderr(err):
                    operations.verify("true", 10)
                for leaked in ("outpass", "verify-env-secret", "pemdata"):
                    self.assertNotIn(leaked, err.getvalue())

    def test_review_prompt_disables_fsmonitor_on_rev_parse(self):
        from indiecode import operations
        calls = []

        def fake_run(argv, *args, **kwargs):
            calls.append(argv)
            if "rev-parse" in argv:
                return subprocess.CompletedProcess(argv, 0, "abc123\n", "")
            fp = kwargs.get("stdout")
            if fp is not None:
                fp.write(b"diff --git a/a b/a\n+line\n")
            return subprocess.CompletedProcess(argv, 0, None, b"")

        with patch.object(operations.subprocess, "run", side_effect=fake_run):
            prompt = operations.review_prompt(base="HEAD")
        self.assertIn("+line", prompt)
        rev_cmd = next(cmd for cmd in calls if "rev-parse" in cmd)
        self.assertEqual(rev_cmd[:4], ["git", "-c", "core.fsmonitor=false", "rev-parse"])

    @unittest.skipUnless(os.name == "posix", "POSIX symlink O_NOFOLLOW")
    def test_project_verification_rejects_symlinks_and_oversized_config(self):
        from indiecode import operations
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            (work / ".indiecode").mkdir(parents=True)
            real = root / "outside.json"
            real.write_text('{"verify_cmd": "true"}')
            cfg = work / ".indiecode" / "config.json"
            cfg.symlink_to(real)
            with patch.multiple(h.STATE, CWD=work, NO_EXTENSIONS=False, MODE="edit",
                                PERMISSIONS={}, SESSION_TRUST=True):
                with self.assertRaises(OSError):
                    operations.project_verification()

            cfg.unlink()
            cfg.write_bytes(b" " * (256 * 1024 + 10))
            with patch.multiple(h.STATE, CWD=work, NO_EXTENSIONS=False, MODE="edit",
                                PERMISSIONS={}, SESSION_TRUST=True):
                with self.assertRaisesRegex(ValueError, "limit"):
                    operations.project_verification()

    def test_local_cli_timeout_sanitization_and_json_redaction(self):
        from indiecode import operations
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir(mode=0o700)
            work = root / "work"
            work.mkdir()
            pol = home / "policy.json"
            pol.write_text(json.dumps({"profiles": {"p": {
                "workspace": str(work), "redact_env": ["CLI_SECRET"],
            }}}))
            pol.chmod(0o600)

            # TimeoutExpired caught cleanly in local_cli
            out = io.StringIO()
            with patch.multiple(h.STATE, HARNESS_HOME=home, CWD=work, RPC_SINK=None), \
                 patch.object(operations, "inspect_host",
                              side_effect=subprocess.TimeoutExpired(["systemctl"], 10)), \
                 redirect_stdout(out):
                code = operations.local_cli(["inspect", "services", "--json"])
            self.assertEqual(code, 1)
            err_evt = json.loads(out.getvalue())
            self.assertEqual(err_evt["type"], "error")
            self.assertIn("timed out", err_evt["error"])

            # Plain text sanitized and JSON redacted with policy.filter_output
            fake_doc = {
                "ok": True,
                "checks": [{"name": "sample", "status": "ok",
                            "detail": "password=docsecret \x1b[31mcli-secret-val\x1b[0m\u202e"}],
            }
            with patch.multiple(h.STATE, HARNESS_HOME=home, CWD=work, RPC_SINK=None), \
                 patch.dict(os.environ, {"CLI_SECRET": "cli-secret-val"}), \
                 patch.object(operations, "doctor", return_value=fake_doc):
                plain = io.StringIO()
                with redirect_stdout(plain):
                    self.assertEqual(operations.local_cli(["doctor"]), 0)
                for leaked in ("docsecret", "cli-secret-val", "\x1b[31m", "\u202e"):
                    self.assertNotIn(leaked, plain.getvalue())

                js_out = io.StringIO()
                with redirect_stdout(js_out):
                    self.assertEqual(operations.local_cli(["doctor", "--json"]), 0)
                for leaked in ("docsecret", "cli-secret-val"):
                    self.assertNotIn(leaked, js_out.getvalue())
                parsed = json.loads(js_out.getvalue())
                self.assertTrue(parsed["ok"])


if __name__ == "__main__":
    unittest.main()
