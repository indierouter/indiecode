#!/usr/bin/env python3
"""Offline Docker policy checks and opt-in tests against a local Docker Engine."""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import indiecode as h
from fake_openai import FakeOpenAI
from indiecode.sandbox import DockerSandbox, SandboxError, load_sandbox
from indiecode.sdk import Client
from indiecode.server import Run, RunRegistry, _sandbox_payload, serve
from test_server import _start_api_server, _stop_api_server


def _policy(root):
    workspace, state = root / "workspace", root / "private"
    workspace.mkdir()
    state.mkdir()
    (state / "sessions").mkdir()
    return DockerSandbox(("docker",), "sha256:" + "0" * 64, "none", workspace, state,
                         256, 500, 32, 1000, 1000)


def test_docker_command_separates_workspace_and_sessions():
    with tempfile.TemporaryDirectory() as directory:
        policy = _policy(Path(directory))
        project = policy.workspace / "project"
        project.mkdir()
        worker = policy.worker(str(project), "plan", None, 8)
        try:
            args = worker._create_command()
            for flag, value in (("--network", "none"), ("--cap-drop", "ALL"),
                                ("--security-opt", "no-new-privileges=true"), ("--user", "1000:1000"),
                                ("--memory", "256m"), ("--memory-swap", "256m"), ("--cpus", "0.500"),
                                ("--pids-limit", "32"), ("--workdir", "/work/project"), ("--pull", "never")):
                assert args[args.index(flag) + 1] == value
            assert "--read-only" in args and "--no-extensions" in args
            mounts = [args[i + 1] for i, arg in enumerate(args) if arg == "--mount"]
            assert mounts == [f"type=bind,src={policy.workspace},dst=/work,bind-recursive=disabled,readonly",
                              f"type=bind,src={worker.files},dst=/state/sessions,bind-recursive=disabled"]
        finally:
            worker.close()


def test_unavailable_sandbox_fails_closed():
    with mock.patch.dict(os.environ, {"INDIECODE_SERVER_SANDBOX": "docker"}):
        with mock.patch("indiecode.sandbox.shutil.which", return_value=None):
            try:
                serve(port=0)
                assert False, "server started without the requested Docker CLI"
            except SystemExit as error:
                assert "Docker CLI" in str(error)
    with mock.patch.dict(os.environ, {"INDIECODE_SERVER_SANDBOX": "typo"}):
        try:
            serve(port=0)
            assert False, "server accepted an invalid worker policy"
        except SystemExit as error:
            assert "process or docker" in str(error)


def test_container_payload_only_passes_selected_provider_and_run_environment():
    with tempfile.TemporaryDirectory() as directory:
        policy = _policy(Path(directory))
        run = Run("test", "prompt", str(policy.workspace), sandbox=policy, model="@native:model-id",
                  env={"RUN_ENV": "one"}, secrets={"RUN_SECRET": "two"})
        configs = {"native": {"base_url": "http://model.invalid", "api_key_env": "TEST_PROVIDER_KEY",
                              "api": "anthropic", "max_tokens": 32, "prompt_caching": True},
                   "other": {"base_url": "http://other.invalid", "api_key": "other-key"}}
        with mock.patch.object(h.STATE, "PROVIDERS", configs), mock.patch.dict(os.environ, {
            "TEST_PROVIDER_KEY": "test-key", "HIDDEN_HOST_VALUE": "do not pass",
            "INDIECODE_SERVER_API_KEY": "server-key",
        }):
            env, provider = json.loads(_sandbox_payload(run))
        assert env["HOME"] == "/tmp/home" and env["INDIECODE_CWD"] == "/work"
        assert env["RUN_ENV"] == "one" and env["RUN_SECRET"] == "two"
        assert "INDIECODE_SERVER_API_KEY" not in env and "HIDDEN_HOST_VALUE" not in env
        assert "TEST_PROVIDER_KEY" not in env and "other-key" not in env.values()
        assert provider == {"base_url": "http://model.invalid", "api_key": "test-key",
                            "model": "model-id", "api": "anthropic", "max_tokens": 32,
                            "prompt_caching": True}


def test_worker_session_cannot_replace_another_session_or_follow_symlinks():
    with tempfile.TemporaryDirectory() as directory:
        policy = _policy(Path(directory))
        worker = policy.worker(str(policy.workspace), "edit", None, 8)
        try:
            private = Path(directory) / "secret"
            private.write_text("server-only")
            staged = worker.files / "session.jsonl"
            staged.symlink_to(private)
            try:
                worker.save_session("session")
                assert False, "persisted a session symlink"
            except SandboxError:
                assert not (policy.sessions / "session.jsonl").exists()
            staged.unlink()
            staged.write_text("original")
            worker.save_session("session")
            saved = policy.sessions / "session.jsonl"
            assert saved.read_text() == "original"
            staged.write_text("replacement")
            try:
                worker.save_session("session")
                assert False, "replaced a session without resuming it"
            except SandboxError:
                assert saved.read_text() == "original"
            worker.session_id = "session"
            worker.save_session("session")
            assert saved.read_text() == "replacement"
        finally:
            worker.close()


def _docker_policy(workspace, home, network="none"):
    with mock.patch.dict(os.environ, {
        "INDIECODE_SERVER_SANDBOX": "docker", "INDIECODE_SERVER_SANDBOX_IMAGE": os.environ["TEST_DOCKER_IMAGE"],
        "INDIECODE_SERVER_SANDBOX_NETWORK": network, "INDIECODE_SERVER_SANDBOX_CPU_MILLICORES": "500",
        "INDIECODE_SERVER_SANDBOX_MEMORY_MIB": "256", "INDIECODE_SERVER_SANDBOX_PIDS": "40",
    }):
        return load_sandbox(workspace, home, None)


def docker_limits_and_mounts():
    probe = """
import json, os
from pathlib import Path
def writes(path):
    try:
        Path(path).write_text('probe')
        return True
    except OSError:
        return False
cg = Path('/sys/fs/cgroup')
routing = Path('/proc/net/route').read_text().splitlines()
print(json.dumps({'uid': os.getuid(), 'pid_limit': (cg / 'pids.max').read_text().strip(),
    'mem_limit': (cg / 'memory.max').read_text().strip(), 'cpu': (cg / 'cpu.max').read_text().split(),
    'root_write': writes('/etc/indiecode-test'), 'workspace_write': writes('/work/marker'),
    'temp_write': writes('/tmp/marker'), 'docker_socket': Path('/var/run/docker.sock').exists(),
    'routes': len(routing) - 1, 'workspace_read': Path('/work/input').read_text()}), flush=True)
"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        workspace, home = root / "workspace", root / "home"
        workspace.mkdir(mode=0o777)
        workspace.chmod(0o777)
        home.mkdir()
        (workspace / "input").write_text("visible")
        policy = _docker_policy(workspace, home)
        for mode in ("plan", "edit"):
            worker = policy.worker(str(workspace), mode, None, 5)
            try:
                with mock.patch("indiecode.sandbox._BOOTSTRAP", probe):
                    process = worker.start()
                stdout, stderr = process.communicate(timeout=10)
                assert process.returncode == 0, stderr
                assert json.loads(stdout) == {
                    "uid": policy.uid, "pid_limit": "40", "mem_limit": str(256 * 1024 * 1024),
                    "cpu": ["50000", "100000"], "root_write": False, "workspace_write": mode == "edit",
                    "temp_write": True, "docker_socket": False, "routes": 0, "workspace_read": "visible",
                }, stdout
            finally:
                worker.close()


def docker_api_lifecycle():
    gateway = subprocess.check_output(
        ["docker", "network", "inspect", "--format", "{{(index .IPAM.Config 0).Gateway}}", "bridge"],
        text=True,
    ).strip()

    class BridgeProvider(FakeOpenAI):
        def __init__(self):
            self.requests = []
            self.server = http.server.ThreadingHTTPServer((gateway, 0), self._handler())
            self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    with tempfile.TemporaryDirectory() as directory, BridgeProvider() as provider:
        root = Path(directory)
        workspace, home = root / "workspace", root / "home"
        workspace.mkdir()
        home.mkdir()
        policy = _docker_policy(workspace, home, network="bridge")
        configs = {"bridge": {"base_url": f"http://{gateway}:{provider.server.server_port}/v1",
                              "model": "fake-model", "api_key": "provider-test-key"}}
        with mock.patch.object(h.STATE, "PROVIDERS", configs), mock.patch.object(h.STATE, "ACTIVE_PROVIDER", "bridge"):
            server, port = _start_api_server(workspace_root=workspace, registry=RunRegistry(sandbox=policy))
            client = Client(f"http://127.0.0.1:{port}")
            try:
                result = client.run("What is 2+2?", mode="plan", sandbox={"mode": "docker"})
                assert result.sandbox == "docker" and result.status == "done" and result.text == "Four", result
                assert client.sessions()[0]["id"] == result.session_id
                assert client.session(result.session_id)["messages"]
                resumed = client.resume(result.session_id, "What is 2+2 again?", sandbox={"mode": "docker"})
                assert resumed.status == "done" and resumed.session_id == result.session_id, resumed
                timed = client.run("please sleep 30", mode="yolo", timeout=1)
                assert timed.status == "failed" and timed.reason == "timeout", timed
                slow = client.run("please sleep 30", mode="yolo", secrets={"RUN_SECRET": "synthetic-run-key"},
                                  wait=False)
                name = None
                for event in slow.stream_events():
                    if event.get("type") == "session":
                        name = server.registry.get(slow.id)._container.name
                        inspection = subprocess.check_output(["docker", "inspect", name], text=True)
                        assert not any(data in inspection for data in (
                            "please sleep 30", "provider-test-key", "synthetic-run-key",
                        )), "run inputs were stored in Docker container metadata"
                        slow.abort()
                assert slow.wait(timeout=10, poll_interval=0.1).status == "aborted"
                assert name is not None
                inspection = subprocess.run(["docker", "inspect", name], capture_output=True)
                assert inspection.returncode != 0, "aborted worker container remained on the host"
            finally:
                _stop_api_server(server)


if __name__ == "__main__":
    tests = [test for name, test in sorted(globals().items()) if name.startswith("test_")]
    if os.environ.get("TEST_DOCKER_IMAGE"):
        tests.extend([docker_limits_and_mounts, docker_api_lifecycle])
    for test in tests:
        test()
        print(f"  {test.__name__} OK", flush=True)
    print(f"\nALL {len(tests)} SANDBOX TESTS PASSED")
