"""Tests for operator-managed workspace permissions and audit integrity."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fake_openai import FakeOpenAI

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from indiecode import permissions, policy
from indiecode.state import STATE


class PolicyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.file = self.home / "policy.json"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("INDIECODE_", "HARNESS_"))}
        self.env.update(HOME=str(self.root), INDIECODE_HOME=str(self.home),
                        INDIECODE_CWD=str(self.workspace), INDIECODE_ENVIRONMENT="staging")
        state = patch.multiple(STATE, HARNESS_HOME=self.home, CWD=self.workspace,
                               MODE="edit", PERMISSIONS={}, SESSION_TRUST=False)
        state.start()
        self.addCleanup(state.stop)
        environment = patch.dict(os.environ, {"INDIECODE_ENVIRONMENT": "staging"})
        environment.start()
        self.addCleanup(environment.stop)

    def config(self, **settings):
        entry = {"workspace": str(self.workspace), **settings}
        self.write({"profiles": {"staging": entry}})

    def write(self, document):
        self.file.write_text(json.dumps(document))
        self.file.chmod(0o600)

    def cli(self, *args, expected=0, env=None):
        process = subprocess.run([sys.executable, "-m", "indiecode", *args, "--json"],
                                 capture_output=True, stdin=subprocess.DEVNULL, text=True,
                                 env=self.env | (env or {}), cwd=ROOT, timeout=15)
        self.assertEqual(process.returncode, expected, (process.stdout, process.stderr))
        return [json.loads(line) for line in process.stdout.splitlines()]

    def test_production_stays_read_only_with_explicit_allow_and_session_trust(self):
        self.config(environment="production")
        with patch.dict(os.environ, {"INDIECODE_ENVIRONMENT": "production"}), patch.multiple(
            STATE, SESSION_TRUST=True, MODE="yolo", PERMISSIONS={"allow": ["Bash(*)", "Write(*)"]}
        ):
            self.assertEqual(permissions.check_permission("repo", {"action": "symbols"})[0], "allow")
            self.assertEqual(permissions.check_permission("read", {"path": "config"})[0], "allow")
            for name in ("write", "bash", "codemode", "task", "mcp__client__action"):
                self.assertEqual(permissions.check_permission(name, {})[0], "deny")
            self.assertFalse(permissions.is_trusted(self.workspace))
        report, = self.cli("policy", "show", env={"INDIECODE_ENVIRONMENT": "production"})
        self.assertTrue(report["read_only"])
        self.assertTrue(report["extensions_blocked"])
        self.cli("verify", "--command", "touch forbidden", expected=3,
                 env={"INDIECODE_ENVIRONMENT": "production"})
        self.assertFalse((self.workspace / "forbidden").exists())

    def test_workspaces_are_scoped_by_location_and_environment(self):
        child = self.workspace / "prod"
        child.mkdir()
        self.write({"profiles": {
            "any": {"workspace": str(self.workspace), "block_extensions": True},
            "child-staging": {"workspace": str(child), "environment": "staging",
                              "require_grants": True},
            "child-prod": {"workspace": str(child), "environment": "production",
                           "read_only": True},
        }})
        self.assertEqual(policy.active_profile(self.workspace).name, "any")
        self.assertEqual(policy.active_profile(child).name, "child-staging")
        self.assertTrue(policy.active_profile(child).block_extensions)
        self.assertEqual(policy.active_profile(self.root).name, "default")
        with patch.dict(os.environ, {"INDIECODE_ENVIRONMENT": "production"}):
            self.assertEqual(policy.active_profile(child).name, "child-prod")
            self.assertTrue(policy.active_profile(self.root).read_only)

    @unittest.skipUnless(os.name == "posix", "operator policy writes")
    def test_exact_grants_expire_and_do_not_follow_subprocess_checkout(self):
        self.config(environment="staging", require_grants=True, deny=["Write(blocked.txt)"], grants=[
            {"tool": "bash", "target": "printf old", "expires_at": "2000-01-01T00:00:00Z"},
        ])
        report, = self.cli("policy", "grant", "--tool", "bash", "--target",
                           "printf allowed", "--minutes", "5")
        self.assertEqual(report["profile"], "staging")
        self.assertEqual(permissions.check_permission("bash", {"command": "printf allowed"})[0], "allow")
        self.assertEqual(permissions.check_permission("bash", {"command": "printf old"})[0], "deny")
        self.assertEqual(permissions.check_permission("bash",
                                                      {"command": "printf allowed; printf more"})[0], "deny")
        self.cli("policy", "grant", "--tool", "write", "--target", "blocked.txt")
        self.assertEqual(permissions.check_permission("write", {"path": "blocked.txt"})[0], "deny")
        self.cli("policy", "grant", "--tool", "write", "--target", "../escape", expected=3)
        worker = self.root / "worker"
        worker.mkdir()
        with patch.object(STATE, "POLICY_CWD", self.workspace, create=True), patch.object(
            STATE, "CWD", worker
        ):
            self.assertEqual(policy.active_profile().name, "staging")
            self.assertEqual(permissions.check_permission("bash", {"command": "printf allowed"})[0], "deny")
            self.assertEqual(permissions.check_permission("read", {"path": "file.txt"})[0], "allow")
        with patch.dict(os.environ, {"INDIECODE_ENVIRONMENT": "development"}):
            self.assertEqual(policy.active_profile().name, "default")

    def test_bad_policy_fails_closed(self):
        self.config(read_only=False)
        self.file.chmod(0o644)
        self.assertEqual(permissions.check_permission("read", {"path": "file.txt"})[0], "deny")
        self.assertTrue(policy.active_profile().block_extensions)
        self.cli("policy", "show", expected=3)
        self.file.chmod(0o600)
        self.file.write_text("{")
        self.assertEqual(permissions.check_permission("bash", {"command": "printf hi"})[0], "deny")
        self.cli("doctor", expected=1)

    def test_filtering_masks_secret_shapes_and_named_environment_values(self):
        self.config(redact_env=["DEPLOY_TOKEN"])
        with patch.dict(os.environ, {"DEPLOY_TOKEN": "operator-secret"}):
            filtered = policy.filter_output(
                json.dumps({"password": 'random-credential"hidden', "service": "api"}) + "\n"
                "Authorization: Basic u3Z6eQ==\n"
                "AWS_SECRET_ACCESS_KEY=temporary-cloud-credential\n"
                "custom output operator-secret\n"
                "-----BEGIN PRIVATE KEY-----\nprivate-key-value\n-----END PRIVATE KEY-----\n"
            )
        self.assertEqual(json.loads(filtered.splitlines()[0]), {"password": "[redacted]", "service": "api"})
        for secret_text in ("random-credential", "hidden", "u3Z6eQ==", "temporary-cloud-credential",
                            "operator-secret", "private-key-value"):
            self.assertNotIn(secret_text, filtered)

    def test_tool_result_reaches_model_only_after_filtering(self):
        self.config(redact_env=["HIDE_INTEGRATION_RESULT"])
        with FakeOpenAI() as fake:
            events = self.cli("run", "run quick", env={
                "INDIECODE_BASE_URL": fake.base_url,
                "INDIECODE_MODEL": "fake-model",
                "HIDE_INTEGRATION_RESULT": "integration-ok",
            })
            result = next(message["content"] for request in fake.requests[1:]
                          for message in request["messages"] if message["role"] == "tool")
            self.assertIn("[redacted]", result)
            self.assertNotIn("integration-ok", result)
            logged = next(event["result"] for event in events if event["type"] == "tool_result")
            self.assertEqual(result, logged)

    @unittest.skipUnless(os.name == "posix", "operator policy writes")
    def test_extension_digest_signature_and_production_block(self):
        plugin = self.workspace / "extension.py"
        plugin.write_text("def register(registry):\n    pass\n")
        self.config(environment="staging", require_signed_extensions=True)
        self.cli("policy", "init-signing-key")
        result, = self.cli("policy", "digest", plugin.name, "--sign")
        manifest = {plugin.name: {"sha256": result["sha256"], "hmac_sha256": result["hmac_sha256"]}}
        self.config(environment="staging", require_signed_extensions=True, extension_digests=manifest)
        policy.verify_extension(plugin, plugin.read_bytes())
        with self.assertRaisesRegex(policy.PolicyError, "digest mismatch"):
            policy.verify_extension(plugin, b"changed extension")
        manifest[plugin.name]["hmac_sha256"] = "a" * 64
        self.config(environment="staging", require_signed_extensions=True, extension_digests=manifest)
        with self.assertRaisesRegex(policy.PolicyError, "signature mismatch"):
            policy.verify_extension(plugin, plugin.read_bytes())
        with patch.dict(os.environ, {"INDIECODE_ENVIRONMENT": "production"}):
            with self.assertRaisesRegex(policy.PolicyError, "extensions are blocked"):
                policy.verify_extension(plugin, plugin.read_bytes())

    @unittest.skipUnless(os.name == "posix", "operator audit writes")
    def test_hmac_audit_chain_detects_modified_records_and_anchored_truncation(self):
        self.config(audit=True)
        permissions.check_permission("bash", {"command": "printf private-argument"})
        permissions.check_permission("repo", {"action": "symbols"})
        log = self.home / "audit.jsonl"
        original = log.read_bytes()
        self.assertNotIn(b"private-argument", original)
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        verified, = self.cli("policy", "audit")
        self.assertEqual(verified["records"], 2)
        first, second = original.splitlines(keepends=True)
        log.write_bytes(first.replace(b'"tool":"bash"', b'"tool":"edit"') + second)
        self.cli("policy", "audit", expected=3)
        log.write_bytes(first)
        self.cli("policy", "audit", "--expect-head", verified["head"], expected=3)
        log.write_bytes(original[:-1])
        self.assertEqual(permissions.check_permission("bash", {"command": "touch other"})[0], "deny")

    def test_select_inherits_monotonic_restrictions_from_ancestors(self):
        child = self.workspace / "sub"
        child.mkdir()
        parent_ext = self.workspace / "parent_ext.py"
        parent_ext.write_text("def register(r):\n    pass\n")
        self.write({"profiles": {
            "parent": {
                "workspace": str(self.workspace),
                "require_grants": True,
                "audit": True,
                "require_signed_extensions": True,
                "deny": ["Bash(rm*)", "Write(.env)"],
                "redact_env": ["ORG_SECRET", "SHARED_SECRET"],
                "extension_digests": {parent_ext.name: "0" * 64},
            },
            "child": {
                "workspace": str(child),
                "environment": "staging",
                "audit": False,
                "deny": ["Write(.env)", "Read(private/*)"],
                "redact_env": ["SHARED_SECRET", "APP_SECRET"],
            },
        }})
        selected = policy.active_profile(child)
        self.assertEqual(selected.name, "child")
        self.assertTrue(selected.require_grants)
        self.assertTrue(selected.audit_enabled)
        self.assertTrue(selected.require_signed_extensions)
        self.assertEqual(selected.deny, ("Bash(rm*)", "Write(.env)", "Read(private/*)"))
        self.assertEqual(selected.redact_env, ("ORG_SECRET", "SHARED_SECRET", "APP_SECRET"))
        self.assertIsNotNone(selected.extension_digests)
        self.assertIn(str(parent_ext.resolve()), selected.extension_digests)

        # Parent read_only also forces child read_only and block_extensions
        self.write({"profiles": {
            "parent": {"workspace": str(self.workspace), "read_only": True},
            "child": {"workspace": str(child), "environment": "staging", "read_only": False},
        }})
        selected_ro = policy.active_profile(child)
        self.assertTrue(selected_ro.read_only)
        self.assertTrue(selected_ro.block_extensions)

    @unittest.skipUnless(os.name == "posix", "operator policy writes")
    def test_policy_digest_normalizes_dotdot_and_rejects_symlinks(self):
        indie = self.workspace / ".indiecode"
        indie.mkdir()
        hooks = indie / "hooks.json"
        hooks.write_text('{"on_turn_end": []}\n')
        self.config(environment="staging", require_signed_extensions=True)
        self.cli("policy", "init-signing-key")

        # .. traversal without symlinks normalizes cleanly and verifies in verify_extension()
        result, = self.cli("policy", "digest", ".indiecode/../.indiecode/hooks.json", "--sign")
        self.assertEqual(result["path"], str(hooks.resolve()))
        manifest = {".indiecode/hooks.json": {"sha256": result["sha256"], "hmac_sha256": result["hmac_sha256"]}}
        self.config(environment="staging", require_signed_extensions=True, extension_digests=manifest)
        policy.verify_extension(hooks, hooks.read_bytes())

        # Symlink file, symlink parent dir, and symlink dir + .. are rejected
        link_file = self.workspace / "hooks_link.json"
        link_file.symlink_to(hooks)
        self.cli("policy", "digest", link_file.name, "--sign", expected=3)

        outside = self.root / "outside" / "sub"
        outside.mkdir(parents=True)
        (self.root / "outside" / "hooks.json").write_text("{}\n")
        link_dir = self.workspace / "link_dir"
        link_dir.symlink_to(outside)
        self.cli("policy", "digest", "link_dir/../hooks.json", "--sign", expected=3)
        link_indie = self.workspace / "link_indie"
        link_indie.symlink_to(indie)
        self.cli("policy", "digest", "link_indie/hooks.json", "--sign", expected=3)

    def test_serve_starts_under_production_and_read_only_policy(self):
        from indiecode import core
        called = []
        with patch("indiecode.server.serve", side_effect=lambda **kw: called.append(kw)), \
                patch.multiple(STATE, MODE="edit", PERMISSIONS={}, NO_EXTENSIONS=False,
                               CONFIG_ERRORS=[], CHECKPOINTS_ENABLED=True):
            # Production environment allows ic --serve without tripping args.plan validation
            with patch.dict(os.environ, {"INDIECODE_ENVIRONMENT": "production"}):
                core._main(["--serve", "--port", "9091"])
                self.assertEqual(len(called), 1)
                self.assertEqual(called[-1]["port"], 9091)
                self.assertTrue(STATE.NO_EXTENSIONS)
                self.assertEqual(STATE.MODE, "plan")
                # Explicit --plan on --serve is still rejected
                with self.assertRaises(SystemExit) as cm:
                    core._main(["--serve", "--plan"])
                self.assertEqual(cm.exception.code, 2)

            # Read-only staging profile also allows ic --serve
            self.config(environment="staging", read_only=True)
            core._main(["--serve", "--port", "9092"])
            self.assertEqual(len(called), 2)
            self.assertEqual(called[-1]["port"], 9092)

    def test_trust_commands_handle_policy_denial_without_crashing(self):
        from indiecode import commands
        class DummySession:
            messages = []
        for env_name, setup in (
            ("production", lambda: None),
            ("staging", lambda: self.config(environment="staging", read_only=True)),
        ):
            setup()
            with patch.dict(os.environ, {"INDIECODE_ENVIRONMENT": env_name}):
                for cmd in ("/trust", "/trust ttl 7"):
                    said = []
                    res = commands.handle_command(cmd, DummySession(), say=said.append)
                    self.assertIsNone(res)
                    self.assertTrue(said and said[-1].startswith("ERROR:"), (env_name, cmd, said))


if __name__ == "__main__":
    unittest.main()
