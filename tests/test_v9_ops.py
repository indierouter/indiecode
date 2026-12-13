"""Exercise operator reports with fake installed clients and private workspaces."""
import errno
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from indiecode import change
from indiecode.ops_probe import ProbeError, run_probe
from indiecode.state import STATE


class OperatorCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.work = self.root / "work"
        self.bin = self.root / "bin"
        for directory in (self.home, self.work, self.bin):
            directory.mkdir(mode=0o700)
        self.calls = self.root / "calls"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("INDIECODE_", "HARNESS_"))}
        self.env.update(HOME=str(self.home), INDIECODE_HOME=str(self.home / ".indiecode"),
                        INDIECODE_CWD=str(self.work), PATH=str(self.bin), CALLS=str(self.calls))
        self.prefix = [sys.executable, "-m", "indiecode"]

    def fake(self, name, body):
        tool = self.bin / name
        tool.write_text(
            "#!" + sys.executable + "\n"
            "import json, os, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "with pathlib.Path(os.environ['CALLS']).open('a') as stream:\n"
            "    print(json.dumps([pathlib.Path(sys.argv[0]).name, *args]), file=stream)\n"
            + body + "\n"
        )
        tool.chmod(0o700)
        if not os.access(tool, os.X_OK):
            # A noexec temp mount can still hold Python fixtures. Only replace
            # the interpreter for these known fake clients, leaving argv intact.
            self.prefix = [sys.executable, "-c", """
import os, shutil, subprocess, sys
from pathlib import Path
from indiecode import main
which = shutil.which
def fixture_path(name, *args, **kwargs):
    path = Path(os.environ["PATH"]) / name
    return str(path) if path.is_file() else which(name, *args, **kwargs)
shutil.which = fixture_path
launch = subprocess.Popen
def fixture(argv, *args, **kwargs):
    if isinstance(argv, list):
        script = Path(os.environ["PATH"]) / argv[0]
        if script.parent == Path(os.environ["PATH"]) and script.is_file():
            argv = [sys.executable, str(script), *argv[1:]]
    return launch(argv, *args, **kwargs)
subprocess.Popen = fixture
main()
"""]

    def run_cli(self, *args, expected=0):
        result = subprocess.run([*self.prefix, *args, "--json"], cwd=ROOT, env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, expected, (result.stdout, result.stderr))
        return json.loads(result.stdout)

    def recorded(self):
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux probes")
    def test_local_health_service_logs_and_packages(self):
        self.fake("systemctl",
                  "if args[0] == 'list-units':\n"
                  "    print('nginx.service loaded failed failed NGINX')\n"
                  "else:\n"
                  "    print('Id=nginx.service\\nLoadState=loaded\\nActiveState=failed\\nMainPID=0')\n")
        self.fake("journalctl",
                  "print(json.dumps({'MESSAGE': 'service stopped', 'PRIORITY': '3', "
                  "'SECRET_FIELD': 'discard this'}))")
        self.fake("apt", "print('Listing...\\nnginx/stable 1.8 amd64 [upgradable from: 1.7]')")
        health = self.run_cli("ops", "health")
        checks = {row["name"]: row for row in health["checks"]}
        self.assertIn("MemTotal", checks["memory"]["data"])
        self.assertIn("ticks", checks["cpu"]["data"])
        self.assertEqual(checks["failed_services"]["data"]["failed_count"], 1)
        service = self.run_cli("ops", "service", "nginx")
        self.assertEqual(service["checks"][0]["data"]["MainPID"], 0)
        self.assertEqual(service["checks"][0]["data"]["ActiveState"], "failed")
        logs = self.run_cli("ops", "logs", "nginx", "--since", "30 minutes ago", "--lines", "10")
        self.assertEqual(logs["checks"][0]["data"]["entries"],
                         [{"MESSAGE": "service stopped", "PRIORITY": "3"}])
        packages = self.run_cli("ops", "updates")
        self.assertEqual(packages["checks"][0]["data"]["updates"][0]["version"], "1.8")
        self.assertIn("--since=30 minutes ago", self.recorded()[2])
        self.assertEqual(self.recorded()[-1], ["apt", "list", "--upgradable"])
        self.assertFalse((self.home / ".indiecode").exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux probes")
    def test_missing_command_and_invalid_unit(self):
        report = self.run_cli("ops", "service", "nginx.service", expected=1)
        self.assertEqual(report["checks"][0]["status"], "unavailable")
        result = subprocess.run([*self.prefix, "ops", "service", "nginx*"], cwd=ROOT,
                                env=self.env, timeout=10, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(self.calls.exists())

    @unittest.skipUnless(os.name == "posix", "fixed POSIX clients")
    def test_container_and_cluster_targets_and_metrics(self):
        self.fake("docker", "print(json.dumps({'ID': '1234', 'State': 'running', 'Env': ['secret']}))")
        self.fake("podman", "print(json.dumps([{'Id': '1234', 'Name': 'worker', 'CPU': '1%'}]))")
        self.fake("kubectl",
                  "if any('/v1/' in arg for arg in args):\n"
                  "    print('Error from server (NotFound): unable to find the resource', file=sys.stderr)\n"
                  "    sys.exit(1)\n"
                  "if any('--raw=' in arg for arg in args):\n"
                  "    row = {'metadata': {'name': 'api'}, 'containers': "
                  "[{'name': 'server', 'usage': {'cpu': '10m', 'memory': '42Mi'}}]}\n"
                  "else:\n"
                  "    row = {'metadata': {'name': 'api'}, 'spec': {'env': 'secret'}, "
                  "'status': {'phase': 'Running'}}\n"
                  "print(json.dumps({'items': [row]}))")
        self.fake("helm", "print(json.dumps([{'name': 'api', 'status': 'deployed'}]))")
        output = self.run_cli("infra", "docker", "--context", "staging")
        self.assertEqual(output["checks"][0]["data"]["items"], [{"ID": "1234", "State": "running"}])
        output = self.run_cli("infra", "podman", "--connection", "testing", "--metrics")
        self.assertEqual(output["checks"][0]["data"]["items"][0]["CPU"], "1%")
        output = self.run_cli("infra", "k8s", "--context", "staging", "--namespace", "app")
        self.assertEqual(output["checks"][0]["data"]["items"],
                         [{"name": "api", "phase": "Running", "containers": []}])
        output = self.run_cli("infra", "metrics", "--context", "staging", "--namespace", "app")
        self.assertEqual(output["checks"][0]["data"]["items"][0]["containers"][0]["usage"]["cpu"], "10m")
        self.run_cli("infra", "helm", "--context", "staging", "--namespace", "app", "--limit", "3")
        calls = self.recorded()
        self.assertEqual(calls[0], ["docker", "--context", "staging", "ps", "--all", "--format", "{{json .}}"])
        self.assertIn("--no-stream", calls[1])
        self.assertEqual(calls[2][:5], ["kubectl", "--context", "staging", "--namespace", "app"])
        self.assertEqual(calls[4][-1], "--raw=/apis/metrics.k8s.io/v1beta1/namespaces/app/pods")
        self.assertIn("--kube-context", calls[5])
        self.assertIn("3", calls[5])

    def test_plan_summary_omits_sensitive_values(self):
        source = self.work / "plan.json"
        source.write_text(json.dumps({
            "format_version": "1.2",
            "variables": {"token": {"value": "secret"}},
            "resource_changes": [
                {"address": "module.a.aws_instance.web", "change": {
                    "actions": ["delete", "create"], "before": "private", "after": "private",
                }},
                {"address": "module.b.aws_instance.node", "change": {"actions": ["no-op"]}},
            ],
            "output_changes": {"state": {"actions": ["update"], "after": "sensitive"}},
        }))
        for engine in ("terraform", "opentofu"):
            report = self.run_cli("infra", engine, str(source))
            data = report["checks"][0]["data"]
            self.assertEqual(data["destructive_count"], 1)
            self.assertEqual(data["resource_action_counts"], {"no-op": 1, "replace": 1})
            self.assertEqual(data["output_changes"]["items"], [{"name": "state", "actions": ["update"]}])
            self.assertNotIn("sensitive", json.dumps(report))
            self.assertNotIn("private", json.dumps(report))
        self.assertFalse(self.calls.exists())

    @unittest.skipUnless(os.name == "posix", "fixed POSIX clients")
    def test_pipeline_cloud_inventory_and_ssh(self):
        self.fake("gh", "print(json.dumps([{'databaseId': 1, 'status': 'completed'}]))")
        self.fake("glab", "print(json.dumps([{'id': 1, 'status': 'failed'}]))")
        self.fake("aws", "print(json.dumps({'Account': '123', 'Arn': 'arn:example', 'UserId': 'id'}))")
        self.fake("az", "print(json.dumps({'id': '123', 'name': 'Testing', 'user': {'name': 'discard'}}))")
        self.fake("gcloud", "print(json.dumps({'projectId': 'testing', 'lifecycleState': 'ACTIVE'}))")
        self.fake("ansible-inventory",
                  "assert os.environ['ANSIBLE_CONFIG'] == os.devnull\n"
                  "assert os.environ['ANSIBLE_INVENTORY_ENABLED'] == 'ini'\n"
                  "print(json.dumps({'web': {'hosts': ['app'], 'vars': {'token': 'secret'}}, "
                  "'_meta': {'hostvars': {'app': {'token': 'secret'}}}}))")
        self.fake("ssh",
                  "print('Linux 6.1\\n0.08 0.10 0.12 1/123 77\\n10.0 20.0\\nMemTotal: 512 kB')")
        source = self.work / "inventory.ini"
        source.write_text("[web]\napp\n")
        self.run_cli("infra", "ci", "github", "--repo", "team/app")
        self.run_cli("infra", "ci", "gitlab", "--repo", "gitlab.example/group/app")
        self.run_cli("infra", "cloud", "aws", "--profile", "staging", "--region", "us-west-1")
        report = self.run_cli("infra", "cloud", "azure", "--subscription", "testing")
        self.assertEqual(report["checks"][0]["data"], {"id": "123", "name": "Testing"})
        self.run_cli("infra", "cloud", "gcp", "--project", "testing")
        report = self.run_cli("infra", "ansible", "--inventory", str(source))
        self.assertEqual(report["checks"][0]["data"]["groups"]["items"],
                         [{"name": "web", "hosts": ["app"]}])
        state = self.home / ".indiecode"
        state.mkdir(mode=0o700)
        profiles = state / "ops-hosts.json"
        profiles.write_text(json.dumps({
            "test": {"approved": True, "host": "test.example", "user": "ops", "port": 2222},
        }))
        self.run_cli("infra", "ssh", "--profile", "test", expected=3)
        profiles.chmod(0o600)
        self.run_cli("infra", "ssh", "--profile", "missing", expected=3)
        output = self.run_cli("infra", "ssh", "--profile", "test")
        self.assertEqual(output["checks"][0]["data"]["load_average"], [0.08, 0.10, 0.12])
        calls = self.recorded()
        self.assertIn("https://gitlab.example/group/app", calls[1])
        self.assertEqual(calls[2][-2:], ["sts", "get-caller-identity"])
        self.assertEqual(calls[-1][-3:-1], ["--", "test.example"])
        self.assertIn("StrictHostKeyChecking=yes", calls[-1])
        self.assertEqual(sum(row[0] == "ssh" for row in calls), 1)

    @unittest.skipUnless(os.name == "posix", "interactive POSIX file changes")
    def test_reload_failure_restores_and_rechecks(self):
        self.env["PATH"] = os.defpath
        target = self.work / "settings"
        target.write_text("old")
        (self.work / "proposal").write_text("new")
        args = ("change", "file", "settings", "--from", "proposal",
                "--validate", "test -s settings", "--reload", "cat settings >> reloads",
                "--check", 'test "$(cat settings)" = old')
        self.approve(args, "apply", self.run_cli(*args), expected=4)
        self.assertEqual(target.read_text(), "old")
        self.assertEqual((self.work / "reloads").read_text(), "newold")
        receipt, = (self.home / ".indiecode" / "changes").glob("*.json")
        self.assertEqual(json.loads(receipt.read_text())["status"], "rolled_back")

    def test_restore_replays_approved_service_steps_even_if_file_already_reverted(self):
        self.env["PATH"] = os.defpath
        config = self.work / "settings"
        config.write_text("old")
        (self.work / "proposal").write_text("new")
        args = ("change", "file", "settings", "--from", "proposal",
                "--validate", "test -s settings", "--reload", "cat settings >> reloads",
                "--check", "test -s reloads")
        self.approve(args, "apply", self.run_cli(*args))
        receipt, = (self.home / ".indiecode" / "changes").glob("*.json")
        config.write_text("old")
        restore = ("change", "restore", receipt.stem)
        plan = self.run_cli(*restore)
        self.assertFalse(plan["changed"])
        self.assertIn("reload", plan["steps"])
        self.approve(restore, "restore", plan)
        self.assertEqual((self.work / "reloads").read_text(), "newold")

    def test_monitoring_clients(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        seen = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                data = [{"uid": "main", "title": "reflection private", "owner": "private"}]
                if self.path.startswith("/api/v1/query"):
                    data = {"status": "success", "data": {"resultType": "vector",
                            "result": [{"value": [1, "1"], "metric": {"job": "app"}}]}}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:" + str(server.server_port)
        self.env["TEST_MONITOR"] = "private"
        for tool in ("prometheus", "grafana"):
            data = self.run_cli("infra", tool, "--url", url, "--token-env", "TEST_MONITOR")
            self.assertNotIn("private", str(data))
            self.assertEqual(data["checks"][0]["data"]["shown"], 1)
        self.assertIn("query=up", seen[0][0])
        self.assertEqual(seen[1][1], "Bearer private")
        self.run_cli("infra", "grafana", "--url", "http://example.invalid", expected=1)

    def test_transactional_change_and_verified_restore(self):
        config = self.work / "service.conf"
        proposed = self.work / "replacement.conf"
        config.write_bytes(b"workers=2\r\n")
        config.chmod(0o640)
        proposed.write_bytes(b"workers=4\r\n")
        args = ("change", "file", config.name, "--from", proposed.name)
        plan = self.run_cli(*args)
        self.assertIn("+workers=4", plan["diff"])
        self.assertFalse((self.home / ".indiecode").exists())
        self.assertEqual(config.read_bytes(), b"workers=2\r\n")
        self.approve(args, "apply", plan)
        self.assertEqual(config.read_bytes(), b"workers=4\r\n")
        self.assertEqual(config.stat().st_mode & 0o777, 0o640)
        receipt, = (self.home / ".indiecode" / "changes").glob("*.json")
        original = json.loads(receipt.read_text())
        self.assertEqual(original["status"], "verified")
        backup = receipt.with_suffix(".before")
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(backup.read_bytes(), b"workers=2\r\n")
        restore = ("change", "restore", receipt.stem)
        config.write_text("workers=5\n")
        self.run_cli(*restore, expected=1)
        config.write_bytes(b"workers=4\r\n")
        self.approve(restore, "restore", self.run_cli(*restore))
        self.assertEqual(config.read_bytes(), b"workers=2\r\n")
        self.assertFalse(self.run_cli(*restore)["changed"])

    @unittest.skipUnless(os.name == "posix", "interactive POSIX file changes")
    def test_transaction_detects_a_stale_preview(self):
        config = self.work / "service.conf"
        proposed = self.work / "replacement.conf"
        config.write_text("workers=2\n")
        proposed.write_text("workers=4\n")
        args = ("change", "file", config.name, "--from", proposed.name)
        self.approve(args, "apply", self.run_cli(*args), expected=1,
                     before_approve=lambda: config.write_text("workers=5\n"))
        self.assertEqual(config.read_text(), "workers=5\n")
        self.assertFalse((self.home / ".indiecode").exists())

    def approve(self, args, action, plan, *, before_approve=None, expected=0):
        master, slave = os.openpty()
        with subprocess.Popen([*self.prefix, *args, "--execute"], cwd=ROOT, env=self.env,
                              stdin=slave, stderr=slave, stdout=subprocess.PIPE) as proc:
            os.close(slave)
            received = bytearray()
            deadline = time.monotonic() + 10
            try:
                while b"approve this file change" not in received:
                    remaining = deadline - time.monotonic()
                    self.assertGreater(remaining, 0, received.decode(errors="replace"))
                    if select.select([master], [], [], remaining)[0]:
                        try:
                            received.extend(os.read(master, 65536))
                        except OSError as exc:
                            if exc.errno == errno.EIO:
                                self.fail(received.decode(errors="replace"))
                            raise
                if before_approve:
                    before_approve()
                os.write(master, f"{action} {plan['sha256'][:12]}\n".encode())
                self.assertEqual(proc.wait(timeout=10), expected, received.decode(errors="replace"))
            finally:
                if proc.poll() is None:
                    proc.kill()
                os.close(master)


@unittest.skipUnless(os.name == "posix", "fixed POSIX clients")
class ProbeTests(unittest.TestCase):
    def test_process_timeout_and_output_cap(self):
        start = time.monotonic()
        with self.assertRaisesRegex(ProbeError, "timed out"):
            run_probe([sys.executable, "-c", "import time; time.sleep(20)"], 1)
        self.assertLess(time.monotonic() - start, 5)
        with patch("indiecode.ops_probe.MAX_OUTPUT", 1024):
            with self.assertRaisesRegex(ProbeError, "output limit"):
                run_probe([sys.executable, "-c", "print('a' * 2048)"], 1)

    def test_failed_verification_triggers_verified_rollback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "service.conf"
            target.write_text("workers=2\n")
            before, info = change._snapshot(target)
            after = "workers=4\n"
            plan = {"before": change._describe_file(before, info),
                    "after": change._describe_file(after, info)}
            verify = change._verify_file

            def fail_after_apply(path, expected):
                if expected == plan["after"]:
                    raise OSError("simulated post-write failure")
                return verify(path, expected)

            with patch.object(STATE, "HARNESS_HOME", root / "home"), patch.object(
                change, "_verify_file", side_effect=fail_after_apply
            ):
                self.assertEqual(change._apply_file(target, plan, before, after, info), 4)
            self.assertEqual(target.read_text(), before)
            receipt, = (root / "home" / "changes").glob("*.json")
            self.assertEqual(json.loads(receipt.read_text())["status"], "rolled_back")


if __name__ == "__main__":
    unittest.main()
