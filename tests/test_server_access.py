"""Server role, workspace, ownership and audit tests without a Docker daemon."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import urllib.error
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from indiecode.sandbox import DockerSandbox
from indiecode.sdk import Client
from indiecode.server import AccessAudit, RunRegistry, _HTTPServer, _access_principals


class ServerAccessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = self.root / "work"
        self.projects = [self.workspace / name for name in ("alpha", "beta")]
        for project in self.projects:
            project.mkdir(parents=True)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.policy = self.root / "access.json"
        self.audit = self.root / "audit.jsonl"
        self.tokens = {"reader": "secret-reader-token", "runner": "secret-runner-token"}
        self.entries = [
            dict(id=name, sha256=hashlib.sha256(self.tokens[name].encode()).hexdigest(),
                 role=role, workspace=scope)
            for name, role, scope in (("reader", "plan", "alpha"), ("runner", "run", "beta"))
        ]
        self.policy.write_text(json.dumps({"keys": self.entries}))
        self.sandbox = DockerSandbox(("docker",), "sha256:" + "0" * 64, "bridge",
                                     self.workspace, self.state, 512, 1000, 128, 1000, 1000,
                                     extensions={"plugins/demo.py": "unused"})
        self.finished = threading.Event()

    def start(self):
        def give_session(run):
            run.session_id = run.session_id or "session_for_" + run.owner
            path = run.sandbox.sessions / f"{run.session_id}.jsonl"
            path.write_text(json.dumps({"type": "header", "cwd": run.sandbox.workdir(run.cwd)}) + "\n")
            run.result = "task completed"
            run.finish("done")
            self.finished.set()

        patcher = patch("indiecode.server._run_worker", side_effect=give_session)
        patcher.start()
        self.addCleanup(patcher.stop)
        principals = _access_principals(self.policy, self.workspace)
        registry = RunRegistry(sandbox=self.sandbox)
        self.server = _HTTPServer("127.0.0.1", 0, set(), self.workspace, registry, set(),
                                  principals=principals, audit=AccessAudit(self.audit))
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        def stop():
            registry.drain(2)
            self.server.shutdown()
            self.server.server_close()
            thread.join(timeout=2)

        self.addCleanup(stop)
        url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.reader = Client(url, api_key=self.tokens["reader"])
        self.runner = Client(url, api_key=self.tokens["runner"])
        self.unknown = Client(url, api_key="invalid-secret-token")

    def denied(self, code, action, *args, **kwargs):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            action(*args, **kwargs)
        with caught.exception as error:
            self.assertEqual(error.code, code, error.read().decode())

    def test_permission_and_workspace_scope(self):
        self.start()
        self.denied(401, self.unknown.health)
        self.assertEqual(self.unknown._get("/livez")["status"], "ok")
        self.denied(403, self.reader.run, "edit", mode="edit")
        self.denied(403, self.runner.run, "unsafe mode", mode="yolo")
        self.denied(403, self.runner.run, "inject", env={"TEST": "value"})
        self.denied(403, self.runner._get, "/v1/metrics")
        self.denied(400, self.reader.run, "outside", cwd="../beta")
        (self.projects[0] / "outside").symlink_to(self.projects[1], target_is_directory=True)
        self.denied(400, self.reader.run, "outside through symlink", cwd="outside")
        reader_result = self.reader.run("automatic plan", wait=False)
        self.assertTrue(self.finished.wait(3))
        record = self.server.registry.get(reader_result.id)
        self.assertEqual(record.mode, "plan")
        self.assertEqual(record.sandbox.workspace, self.projects[0])
        self.assertEqual(record.sandbox.network, "none")
        self.assertEqual(record.sandbox.extensions, {})
        worker = record.sandbox.worker(record.cwd, record.mode, None, 1)
        try:
            arguments = " ".join(worker._create_command())
        finally:
            worker.close()
        self.assertIn(f"src={self.projects[0]},dst=/work,bind-recursive=disabled,readonly", arguments)
        self.assertNotIn(str(self.projects[1]), arguments)
        self.assertIn("--network none", arguments)
        self.finished.clear()
        runner_result = self.runner.run("automatic edit", wait=False)
        self.assertTrue(self.finished.wait(3))
        self.assertEqual(self.server.registry.get(runner_result.id).mode, "edit")
        self.denied(403, reader_result.rewind)

    def test_owner_controls_every_route_and_sessions(self):
        self.start()
        reader_run = self.reader.run("private prompt", wait=False)
        self.assertTrue(self.finished.wait(3))
        self.finished.clear()
        runner_run = self.runner.run("runner prompt", wait=False)
        self.assertTrue(self.finished.wait(3))
        self.assertEqual([row["id"] for row in self.reader.runs(limit=1)], [reader_run.id])
        self.assertEqual([row["id"] for row in self.runner.runs(limit=1)], [runner_run.id])
        for action in ("", "/events", "/diff", "/result"):
            self.denied(404, self.runner._get, f"/v1/runs/{reader_run.id}{action}")
        for action in ("abort", "steer", "rewind"):
            self.denied(404, self.runner._post, f"/v1/runs/{reader_run.id}/{action}", {})
        session_id = self.reader.sessions()[0]["id"]
        self.assertEqual(self.reader.session(session_id)["id"], session_id)
        self.assertNotIn("path", self.reader.sessions()[0])
        self.denied(404, self.runner.session, session_id)
        self.denied(404, self.runner.resume, session_id, "unauthorized")
        self.denied(404, self.runner.run, "unauthorized", session_id=session_id)
        resumed = self.reader.resume("latest", "another read-only task", wait=False)
        self.assertEqual(self.server.registry.get(resumed.id).mode, "plan")
        self.assertEqual(self.server.registry.get(resumed.id).session_id, session_id)
        reader_sessions = self.server.principal_sandboxes["reader"].sessions
        (reader_sessions / "missing_header.jsonl").write_text(json.dumps({"type": "message", "cwd": "/work"}) + "\n")
        (reader_sessions / "missing_cwd.jsonl").write_text(json.dumps({"type": "header"}) + "\n")
        (reader_sessions / "escape_cwd.jsonl").write_text(json.dumps({"type": "header", "cwd": "/work/../beta"}) + "\n")
        self.assertEqual([row["id"] for row in self.reader.sessions()], [session_id])

    def test_audit_logs_routes_without_credentials_or_content(self):
        self.start()
        self.reader.run("secret-prompt-content", wait=False)
        self.denied(401, self.unknown._get, "/v1/runs/embedded-secret?token=query-secret")
        self.denied(403, self.reader.run, "another-secret", mode="edit")
        text = self.audit.read_text()
        rows = [json.loads(line) for line in text.splitlines()]
        self.assertIn(("reader", "POST", "/v1/runs", 201),
                      [(e["principal"], e["method"], e["route"], e["status"]) for e in rows])
        self.assertIn((None, 401), [(e["principal"], e["status"]) for e in rows])
        self.assertTrue(any(e["status"] == 403 for e in rows))
        for secret in (*self.tokens.values(), "invalid-secret-token", "secret-prompt-content",
                       "embedded-secret", "query-secret", "another-secret"):
            self.assertNotIn(secret, text)
        self.assertEqual(self.audit.stat().st_mode & 0o077, 0)

    def test_malformed_policy_and_unsupported_process_mode_fail_closed(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("INDIECODE_", "HARNESS_"))}
        env.update(INDIECODE_SERVER_ACCESS_FILE=str(self.policy), INDIECODE_WORKSPACE_ROOT=str(self.workspace))
        proc = subprocess.run([sys.executable, "-m", "indiecode", "--serve", "--sandbox", "process"],
                              cwd=ROOT, env=env, text=True, capture_output=True, timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("require Docker", proc.stderr)
        for change in ({"sha256": self.tokens["runner"]}, {"role": "admin"}, {"workspace": "../state"},
                       {"workspace": "."}, {"id": self.entries[0]["id"]}):
            entries = [self.entries[0], dict(self.entries[1], **change)]
            self.policy.write_text(json.dumps({"keys": entries}))
            with self.assertRaises(ValueError):
                _access_principals(self.policy, self.workspace)


if __name__ == "__main__":
    unittest.main()
