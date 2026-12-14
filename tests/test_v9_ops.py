"""Exercise operator reports with fake installed clients and private workspaces."""
import errno
import io
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from indiecode import change, infra, ops, ops_probe, policy
from indiecode.ops_probe import ProbeError, check, render, run_probe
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

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux probes")
    def test_ops_and_infra_fail_closed_on_invalid_policy(self):
        self.fake("systemctl", "print('')")
        self.fake("docker", "print('[]')")
        state = self.home / ".indiecode"
        state.mkdir(mode=0o700)
        pol = state / "policy.json"
        pol.write_text('{"profiles": {}}')
        pol.chmod(0o644)
        self.run_cli("ops", "health", expected=3)
        self.run_cli("infra", "docker", "--context", "staging", expected=3)
        pol.chmod(0o600)
        pol.write_text("{broken")
        self.run_cli("ops", "health", expected=3)
        self.run_cli("infra", "docker", "--context", "staging", expected=3)
        self.assertEqual(self.recorded(), [])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux probes")
    def test_updates_parsing_for_apt_dnf_and_pacman(self):
        self.fake("apt",
                  "print('Listing...')\n"
                  "print('WARNING: apt has /usr/bin/apt notice here')\n"
                  "print('/etc/apt/sources.list is configured')\n"
                  "print('nginx/stable 1.8 amd64 [upgradable from: 1.7]')\n")
        report = self.run_cli("ops", "updates")
        data = report["checks"][0]["data"]
        self.assertEqual(data["manager"], "apt")
        self.assertEqual(data["update_count"], 1)
        self.assertEqual(data["updates"][0]["name"], "nginx")
        (self.bin / "apt").unlink()

        self.fake("dnf",
                  "print('bash.x86_64 5.2-1 updates')\n"
                  "print('    indented-pkg.x86_64 1.0 @System')\n"
                  "print('Obsoleting packages')\n"
                  "print('new-pkg.x86_64 2.0 updates')\n"
                  "print('    old-pkg.x86_64 1.0 @System')\n"
                  "sys.exit(100)\n")
        report = self.run_cli("ops", "updates")
        data = report["checks"][0]["data"]
        self.assertEqual(data["manager"], "dnf")
        self.assertEqual([u["name"] for u in data["updates"]], ["bash"])
        (self.bin / "dnf").unlink()

        self.fake("pacman",
                  "print('linux 6.6.1-1 -> 6.6.2-1')\n"
                  "print('mesa 23.3.1-1 -> 23.3.2-1 [ignored]')\n")
        report = self.run_cli("ops", "updates")
        data = report["checks"][0]["data"]
        self.assertEqual(data["manager"], "pacman")
        self.assertEqual([u["name"] for u in data["updates"]], ["linux", "mesa"])

        self.fake("pacman", "sys.exit(1)\n")
        report = self.run_cli("ops", "updates")
        self.assertEqual(report["checks"][0]["data"]["update_count"], 0)

        self.fake("pacman", "print('error: failed to initialize alpm', file=sys.stderr)\nsys.exit(1)\n")
        report = self.run_cli("ops", "updates", expected=1)
        self.assertEqual(report["checks"][0]["status"], "error")
        self.assertIn("alpm", report["checks"][0]["detail"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux probes")
    def test_routes_returns_ipv4_when_ipv6_disabled(self):
        self.fake("ip",
                  "if '-6' in args:\n"
                  "    print('RTNETLINK answers: Operation not supported', file=sys.stderr)\n"
                  "    sys.exit(2)\n"
                  "print(json.dumps([{'dst': 'default', 'dev': 'eth0'}]))\n")
        self.fake("ss", "print('tcp LISTEN 0 128 127.0.0.1:80 0.0.0.0:*')")
        report = self.run_cli("ops", "network")
        checks = {item["name"]: item for item in report["checks"]}
        self.assertEqual(checks["routes"]["status"], "ok")
        self.assertEqual(checks["routes"]["data"]["ipv4"], [{"dst": "default", "dev": "eth0"}])
        self.assertIn("ipv6", checks["routes"]["data"]["unavailable"])

    @unittest.skipUnless(os.name == "posix", "fixed POSIX clients")
    def test_podman_v4_metrics_k8s_nulls_helm_and_ansible_env(self):
        self.fake("podman",
                  "print(json.dumps([{'id': 'abc', 'name': 'web', 'cpu_percent': '2.5%', "
                  "'mem_usage': '10MiB / 1GiB', 'mem_percent': '1.0%', 'net_io': '1kB / 2kB', "
                  "'block_io': '0B / 0B', 'pids': '4', 'cpu_time': '1s', 'avg_cpu': '1.5%'}]))")
        podman = self.run_cli("infra", "podman", "--connection", "local", "--metrics")
        item = podman["checks"][0]["data"]["items"][0]
        self.assertEqual(item["id"], "abc")
        self.assertEqual(item["cpu_percent"], "2.5%")
        self.assertEqual(item["pids"], "4")

        self.fake("kubectl",
                  "if '--raw=' in ' '.join(args):\n"
                  "    print(json.dumps({'items': [{'metadata': {'name': 'p'}, 'containers': None}]}))\n"
                  "elif 'events' in args:\n"
                  "    print(json.dumps({'items': [{'metadata': {'name': 'e1'}, 'type': 'Warning', "
                  "'reason': 'BackOff', 'message': 'CrashLoopBackOff', 'involvedObject': None}]}))\n"
                  "else:\n"
                  "    print(json.dumps({'items': ["
                  "{'metadata': {'name': 'p1'}, 'status': {'phase': 'Pending', 'containerStatuses': None, "
                  "'initContainerStatuses': [{'name': 'init', 'ready': False, 'restartCount': 1, "
                  "'state': {'waiting': {'reason': 'CrashLoopBackOff'}}, "
                  "'lastState': {'terminated': {'reason': 'Error', 'exitCode': 1}}}]}},"
                  "{'metadata': {'name': 'p2'}, 'status': None}]}))")
        pods = self.run_cli("infra", "k8s", "--context", "s", "--namespace", "app")
        p1 = pods["checks"][0]["data"]["items"][0]
        self.assertEqual(p1["containers"], [])
        self.assertEqual(p1["initContainers"][0]["name"], "init")
        self.assertEqual(p1["initContainers"][0]["lastState"]["terminated"]["exitCode"], 1)
        events = self.run_cli("infra", "k8s", "--context", "s", "--namespace", "app", "--resource", "events")
        self.assertEqual(events["checks"][0]["data"]["items"][0]["message"], "CrashLoopBackOff")
        metrics = self.run_cli("infra", "metrics", "--context", "s", "--namespace", "app")
        self.assertEqual(metrics["checks"][0]["data"]["items"][0]["containers"], [])

        plan_file = self.work / "null-plan.json"
        plan_file.write_text(json.dumps({
            "format_version": "1.2",
            "resource_changes": [{"address": "null_resource.a", "previous_address": None,
                                  "change": {"actions": ["no-op"], "importing": None}}],
            "output_changes": None,
        }))
        plan_out = self.run_cli("infra", "terraform", str(plan_file))
        self.assertEqual(plan_out["checks"][0]["data"]["changes"]["count"], 0)
        self.assertEqual(plan_out["checks"][0]["data"]["output_changes"]["count"], 0)

        self.fake("helm", "print('{not json')")
        helm_out = self.run_cli("infra", "helm", "--context", "s", "--namespace", "app", expected=1)
        self.assertEqual(helm_out["checks"][0]["status"], "error")
        self.assertIn("invalid JSON", helm_out["checks"][0]["detail"])

        self.fake("ansible-inventory",
                  "for k in ('ANSIBLE_VAULT_PASSWORD_FILE', 'ANSIBLE_VARS_PLUGINS', "
                  "'ANSIBLE_INVENTORY_PLUGINS'):\n"
                  "    assert k not in os.environ, f'{k} leaked'\n"
                  "print(json.dumps({'all': {'hosts': ['h1']}}))")
        inv = self.work / "hosts.ini"
        inv.write_text("[all]\nh1\n")
        self.env.update(
            ANSIBLE_VAULT_PASSWORD_FILE="/tmp/evil.sh",
            ANSIBLE_VARS_PLUGINS="/tmp/evil_vars",
            ANSIBLE_INVENTORY_PLUGINS="/tmp/evil_inv",
        )
        ans = self.run_cli("infra", "ansible", "--inventory", str(inv))
        self.assertEqual(ans["checks"][0]["status"], "ok")

    def test_monitoring_subpaths_scalar_token_validation_and_scrub(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                if "query=scalar_q" in self.path:
                    data = {"status": "success", "data": {"resultType": "scalar", "result": [1, "42"]}}
                elif "query=malformed_q" in self.path:
                    data = {"status": "success", "data": None}
                elif "query=slow_q" in self.path:
                    time.sleep(2.5)
                    return
                elif self.path.startswith("/sub/prom/api/v1/query"):
                    data = {"status": "success", "data": {"resultType": "vector",
                            "result": [{"value": [1, "1"], "metric": {"job": "a"}}]}}
                else:
                    data = [{"uid": "u1", "title": "ab dashboard"}]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"

        # Reverse-proxy subpath works
        sub_out = self.run_cli("infra", "prometheus", "--url", base + "/sub/prom/")
        self.assertEqual(sub_out["checks"][0]["status"], "ok")
        self.assertTrue(seen[-1][0].startswith("/sub/prom/api/v1/query?"))
        self.assertEqual(sub_out["target"]["origin"], base + "/sub/prom")

        # Scalar response accepted
        scalar = self.run_cli("infra", "prometheus", "--url", base, "--query", "scalar_q")
        self.assertEqual(scalar["checks"][0]["status"], "ok")
        self.assertEqual(scalar["checks"][0]["data"]["value"], [1, "42"])

        # Malformed Prometheus data raises clean ProbeError
        bad = self.run_cli("infra", "prometheus", "--url", base, "--query", "malformed_q", expected=1)
        self.assertEqual(bad["checks"][0]["status"], "error")

        # Dot segments / traversal / query / credentials still blocked
        for bad_url in (base + "/sub/../admin", base + "/sub/%2e%2e/admin",
                        base + "?q=1", f"http://u:p@127.0.0.1:{server.server_port}/sub"):
            self.run_cli("infra", "prometheus", "--url", bad_url, expected=1)

        # Control chars / CRLF in token rejected without leaking raw token
        self.env["BAD_TOKEN"] = "tok-secret\r\nX-Injected: yes"
        bad_tok = self.run_cli("infra", "prometheus", "--url", base, "--token-env", "BAD_TOKEN", expected=1)
        self.assertIn("invalid header characters", bad_tok["checks"][0]["detail"])
        self.assertNotIn("tok-secret", json.dumps(bad_tok))
        self.assertNotIn("X-Injected", json.dumps(bad_tok))

        # Short token (< 3 chars) does not corrupt response strings
        self.env["SHORT_TOKEN"] = "ab"
        short_out = self.run_cli("infra", "grafana", "--url", base, "--token-env", "SHORT_TOKEN")
        self.assertEqual(short_out["checks"][0]["data"]["items"][0]["title"], "ab dashboard")

        # Timeout still has target.origin populated from before thread spawn
        timed = self.run_cli("infra", "prometheus", "--url", base, "--query", "slow_q",
                             "--timeout", "1", expected=1)
        self.assertEqual(timed["checks"][0]["status"], "timeout")
        self.assertEqual(timed["target"]["origin"], base)

        # Iterative scrub handles deeply nested structures without RecursionError
        nested = "secret-tok"
        for _ in range(1500):
            nested = [nested]
        scrubbed = infra._scrub_token(nested, "secret-tok")
        cur = scrubbed
        for _ in range(1500):
            cur = cur[0]
        self.assertEqual(cur, "[redacted]")

    @unittest.skipUnless(os.name == "posix", "interactive POSIX file changes")
    def test_file_change_permissions_redaction_and_null_steps(self):
        state = self.home / ".indiecode"
        state.mkdir(mode=0o700)
        (state / "permissions.json").write_text(json.dumps({
            "deny": ["Read(*.secret)", "Write(*.readonly)"],
        }))
        secret_target = self.work / "app.secret"
        secret_target.write_text("TOP_SECRET_VALUE_999\n")
        proposal = self.work / "prop.txt"
        proposal.write_text("replacement\n")
        # Read denied on target -> exit 3 immediately, no content leaked
        res = subprocess.run([*self.prefix, "change", "file", "app.secret", "--from", "prop.txt", "--json"],
                             cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 3)
        self.assertNotIn("TOP_SECRET_VALUE_999", res.stdout + res.stderr)

        # Read denied on source -> exit 3 immediately, no content leaked
        normal = self.work / "normal.txt"
        normal.write_text("before\n")
        res = subprocess.run([*self.prefix, "change", "file", "normal.txt", "--from", "app.secret", "--json"],
                             cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 3)
        self.assertNotIn("TOP_SECRET_VALUE_999", res.stdout + res.stderr)

        # Write denied on target -> preview omits diff completely
        ro = self.work / "env.readonly"
        ro.write_text("DATABASE_SECRET_LEAK=xyz123\n")
        plan = self.run_cli("change", "file", "env.readonly", "--from", "prop.txt")
        self.assertEqual(plan["policy"]["decision"], "deny")
        self.assertEqual(plan["diff"], "")
        self.assertNotIn("DATABASE_SECRET_LEAK", json.dumps(plan))
        plain = subprocess.run([*self.prefix, "change", "file", "env.readonly", "--from", "prop.txt"],
                               cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(plain.returncode, 0)
        self.assertNotIn("DATABASE_SECRET_LEAK", plain.stdout + plain.stderr)

        # Plain-text diff and command preview filter secrets & ANSI sequences
        pol = state / "policy.json"
        pol.write_text(json.dumps({"profiles": {"w": {
            "workspace": str(self.work), "redact_env": ["CUSTOM_OP_SECRET"],
        }}}))
        pol.chmod(0o600)
        self.env["CUSTOM_OP_SECRET"] = "my-ultra-secret-val"
        normal.write_text("password=oldpass\n")
        proposal.write_text("password=newpass\n\x1b[31mmy-ultra-secret-val\x1b[0m\n")
        plain = subprocess.run([*self.prefix, "change", "file", "normal.txt", "--from", "prop.txt",
                                "--validate", "echo password=cmdsecret"],
                               cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(plain.returncode, 0)
        for leaked in ("oldpass", "newpass", "my-ultra-secret-val", "cmdsecret", "\x1b[31m"):
            self.assertNotIn(leaked, plain.stderr)

        # NUL byte in command rejected in _file_change
        with patch.multiple(STATE, CWD=self.work, HARNESS_HOME=state, CONFIG_ERRORS=[]):
            with self.assertRaises(SystemExit) as cm:
                change._file_change("file", ["normal.txt", "--from", "prop.txt",
                                             "--validate", "echo\x00bad"])
            self.assertEqual(cm.exception.code, 2)

        # Restore with steps: null in receipt works cleanly
        changes_dir = state / "changes"
        changes_dir.mkdir(mode=0o700)
        normal.write_text("after-text\n")
        before_text = "before-text\n"
        _, info = change._snapshot(normal)
        rplan = {
            "cwd": str(self.work.resolve()),
            "path": str(normal.resolve()),
            "before": change._describe_file(before_text, info),
            "after": change._describe_file("after-text\n", info),
            "steps": None,
        }
        rid = "a" * 32
        (changes_dir / f"{rid}.before").write_text(before_text)
        (changes_dir / f"{rid}.before").chmod(0o600)
        (changes_dir / f"{rid}.json").write_text(json.dumps({
            "type": "file_change_receipt",
            "sha256": change._plan_digest(rplan),
            "plan": rplan,
            "status": "verified",
        }))
        (changes_dir / f"{rid}.json").chmod(0o600)
        restore_plan = self.run_cli("change", "restore", rid)
        self.assertTrue(restore_plan["changed"])

    @unittest.skipUnless(os.name == "posix", "POSIX private directory check")
    def test_shell_change_validates_private_changes_dir(self):
        state = self.home / ".indiecode"
        state.mkdir(mode=0o700)
        bad_dir = state / "changes"
        bad_dir.mkdir(mode=0o755)
        bad_dir.chmod(0o755)
        steps = {"apply": "true", "check": "true", "rollback": "true"}
        plan = dict(cwd=str(self.work.resolve()), timeout=300, steps=steps, uid=os.geteuid())
        digest = __import__("hashlib").sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        fake_stdin = io.StringIO(f"apply {digest[:12]}\n")
        fake_stdin.isatty = lambda: True
        fake_stderr = io.StringIO()
        fake_stderr.isatty = lambda: True
        with patch.multiple(STATE, CWD=self.work.resolve(), HARNESS_HOME=state, CONFIG_ERRORS=[],
                            PERMISSIONS={}, MODE="edit"), \
             patch.object(sys, "stdin", fake_stdin), patch.object(sys, "stderr", fake_stderr):
            with self.assertRaises(PermissionError):
                change._shell_change(["--apply", "true", "--check", "true", "--rollback", "true", "--execute"])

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

    def test_run_probe_sanitizes_env_and_handles_killpg_error(self):
        probe_script = (
            "import json, os; "
            "print(json.dumps({k: os.environ.get(k) for k in "
            "['INDIECODE_API_KEY', 'HARNESS_API_KEY', 'INDIECODE_SERVER_API_KEY', "
            "'INDIECODE_WORKER_PROMPT', 'OPENAI_API_KEY', 'CUSTOM_LLM_KEY', "
            "'AWS_ACCESS_KEY_ID', 'KUBECONFIG', 'GITHUB_TOKEN', 'EXPLICIT_VAR']}))"
        )
        env_patch = {
            "INDIECODE_API_KEY": "sk-indie",
            "HARNESS_API_KEY": "sk-harness",
            "INDIECODE_SERVER_API_KEY": "srv-secret",
            "INDIECODE_WORKER_PROMPT": "prompt-secret",
            "OPENAI_API_KEY": "sk-openai",
            "CUSTOM_LLM_KEY": "sk-custom",
            "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE",
            "KUBECONFIG": "/tmp/kubeconfig",
            "GITHUB_TOKEN": "ghp_example",
        }
        with patch.dict(os.environ, env_patch), \
             patch.dict(STATE.PROVIDERS, {"custom": {"api_key_env": "CUSTOM_LLM_KEY"}}), \
             patch.object(STATE, "BASH_INHERIT_API_KEYS", False):
            out, _ = run_probe([sys.executable, "-c", probe_script], 5,
                               env={"EXPLICIT_VAR": "kept", "OPENAI_API_KEY": "explicit-override"})
            seen = json.loads(out)
            for stripped in ("INDIECODE_API_KEY", "HARNESS_API_KEY", "INDIECODE_SERVER_API_KEY",
                             "INDIECODE_WORKER_PROMPT", "CUSTOM_LLM_KEY"):
                self.assertIsNone(seen[stripped], stripped)
            self.assertEqual(seen["OPENAI_API_KEY"], "explicit-override")
            self.assertEqual(seen["AWS_ACCESS_KEY_ID"], "AKIAEXAMPLE")
            self.assertEqual(seen["KUBECONFIG"], "/tmp/kubeconfig")
            self.assertEqual(seen["GITHUB_TOKEN"], "ghp_example")
            self.assertEqual(seen["EXPLICIT_VAR"], "kept")

        with patch.dict(os.environ, env_patch), \
             patch.object(STATE, "BASH_INHERIT_API_KEYS", True):
            out, _ = run_probe([sys.executable, "-c", probe_script], 5)
            seen = json.loads(out)
            self.assertEqual(seen["INDIECODE_API_KEY"], "sk-indie")
            self.assertEqual(seen["OPENAI_API_KEY"], "sk-openai")
            self.assertIsNone(seen["INDIECODE_SERVER_API_KEY"])
            self.assertIsNone(seen["INDIECODE_WORKER_PROMPT"])

        with patch("indiecode.ops_probe.os.killpg", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(ProbeError, "timed out"):
                run_probe([sys.executable, "-c", "import time; time.sleep(20)"], 1)

    def test_check_catches_recursion_error_and_render_filters_secrets(self):
        result = check("deep", lambda: (_ for _ in ()).throw(RecursionError("too deep")))
        self.assertEqual(result["status"], "error")
        self.assertIn("too deep", result["detail"])

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            home.mkdir(mode=0o700)
            work = root / "work"
            work.mkdir()
            pol = home / "policy.json"
            pol.write_text(json.dumps({"profiles": {"p": {
                "workspace": str(work), "redact_env": ["REPORT_SECRET"],
            }}}))
            pol.chmod(0o600)
            report = {
                "command": "ops logs",
                "target": "host",
                "ok": True,
                "checks": [{
                    "name": "journal",
                    "status": "ok",
                    "detail": "Authorization: Bearer tok123456",
                    "data": {
                        "msg": "password=dbpass123 custom=envsecretval",
                        "pem": "-----BEGIN PRIVATE KEY-----\nabcdef\n-----END PRIVATE KEY-----",
                    },
                }],
            }
            with patch.multiple(STATE, HARNESS_HOME=home, CWD=work, RPC_SINK=None), \
                 patch.dict(os.environ, {"REPORT_SECRET": "envsecretval"}):
                for as_json in (True, False):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        render(report, as_json)
                    rendered = buf.getvalue()
                    for secret in ("tok123456", "dbpass123", "envsecretval", "abcdef"):
                        self.assertNotIn(secret, rendered)
                    if as_json:
                        parsed = json.loads(rendered)
                        self.assertEqual(parsed["checks"][0]["status"], "ok")

    def test_proc_sys_permission_errors_degrade_gracefully(self):
        def fake_read(path):
            if path.endswith("/io") or path.endswith("ip_forward") or "selinux" in path:
                raise PermissionError("EACCES")
            if "apparmor" in path:
                raise OSError("EPERM")
            if path.endswith("/cpu"):
                return "some avg10=0.00 avg60=0.00 avg300=0.00 total=10\n"
            if path.endswith("/memory"):
                raise FileNotFoundError("ENOENT")
            if "attr/current" in path:
                raise PermissionError("EACCES")
            return "1\n"

        with patch.object(ops, "_read", side_effect=fake_read), \
             patch("indiecode.ops.shutil.which", return_value=None):
            pressure = ops._pressure()
            self.assertIn("cpu", pressure["resources"])
            self.assertEqual(set(pressure["unavailable"]), {"memory", "io"})
            settings = ops._kernel_settings()
            self.assertEqual(settings["aslr"], 1)
            self.assertIsNone(settings["ipv4_forwarding"])
            mac = ops._mac(5)
            self.assertEqual(mac["selinux"], "unknown")
            self.assertEqual(mac["apparmor"], "unknown")
            self.assertIsNone(mac["process_label"])

    def test_apply_file_pre_replace_failure_disk_full_receipt_and_audit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            home.mkdir(mode=0o700)
            work = root / "work"
            work.mkdir()
            pol = home / "policy.json"
            pol.write_text(json.dumps({"audit": True, "profiles": {"p": {
                "workspace": str(work), "audit": True,
            }}}))
            pol.chmod(0o600)
            target = work / "service.conf"
            target.write_text("workers=2\n")
            before, info = change._snapshot(target)
            after = "workers=4\n"
            plan = {"before": change._describe_file(before, info),
                    "after": change._describe_file(after, info)}

            # (a) Failure BEFORE _replace_file succeeds -> status "failed" (not "rolled_back")
            with patch.multiple(STATE, HARNESS_HOME=home, CWD=work), \
                 patch.object(change, "_replace_file", side_effect=OSError("disk full")), \
                 redirect_stderr(io.StringIO()):
                code = change._apply_file(target, plan, before, after, info)
            self.assertEqual(code, 4)
            receipt_files = list((home / "changes").glob("*.json"))
            self.assertEqual(len(receipt_files), 1)
            self.assertEqual(json.loads(receipt_files[0].read_text())["status"], "failed")
            # (c) Audit record emitted for change_executed
            audit_lines = [json.loads(line) for line in (home / "audit.jsonl").read_text().splitlines()]
            self.assertTrue(any(rec["event"] == "change_executed" and rec["status"] == "failed"
                                for rec in audit_lines))

            # (b) Disk-full final _receipt_write after rollback failure preserves exit code 5 and prints rollback_failed
            real_write = change._receipt_write
            calls = []

            def fail_final_write(path, rec):
                calls.append(rec["status"])
                if rec["status"] == "rollback_failed":
                    raise OSError("no space left on device")
                return real_write(path, rec)

            def fail_verify_after(path, expected):
                if expected == plan["after"]:
                    raise OSError("post-write failed")
                return change._snapshot(path)[1]

            err_buf = io.StringIO()
            with patch.multiple(STATE, HARNESS_HOME=home, CWD=work), \
                 patch.object(change, "_verify_file", side_effect=fail_verify_after), \
                 patch.object(change, "_rollback_file", side_effect=OSError("rollback failed")), \
                 patch.object(change, "_receipt_write", side_effect=fail_final_write), \
                 redirect_stderr(err_buf):
                code = change._apply_file(target, plan, before, after, info)
            self.assertEqual(code, 5)
            self.assertIn("rollback_failed", err_buf.getvalue())
            audit_lines = [json.loads(line) for line in (home / "audit.jsonl").read_text().splitlines()]
            self.assertTrue(any(rec["event"] == "change_executed" and rec["status"] == "rollback_failed"
                                for rec in audit_lines))


if __name__ == "__main__":
    unittest.main()
