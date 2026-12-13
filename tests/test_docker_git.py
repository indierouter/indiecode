#!/usr/bin/env python3
"""Docker checkpoint policy and opt-in Git integration tests."""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.error
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import indiecode as h
from fake_openai import FakeOpenAI
from indiecode import docker_git
from indiecode.sandbox import DockerWorker, SandboxError
from indiecode.sdk import Client
from indiecode.server import RunRegistry
from test_sandbox import _docker_policy, _policy
from test_server import _start_api_server, _stop_api_server


def test_checkpoint_worker_has_no_agent_mounts_or_network():
    with tempfile.TemporaryDirectory() as directory:
        policy = replace(_policy(Path(directory)), network="bridge", extensions=True)
        worker = policy.worker(str(policy.workspace), "edit", None, 30)
        try:
            args = worker._create_command(script=docker_git._BOOTSTRAP)
            assert args[args.index("--network") + 1] == "none"
            assert args.count("--mount") == 1
            assert args[args.index("--mount") + 1].startswith(f"type=bind,src={policy.workspace},dst=/work,")
            assert "--worker" not in args and "-I" in args
            assert "--read-only" in args and "--cap-drop" in args
        finally:
            worker.close()


def test_checkpoint_deadline_and_output_limit_cleanup():
    for script, timeout, expected in (("import time; time.sleep(10)", 0.5, "timed out"),
                                      ("import sys; sys.stdin.read(); print('x' * 2048)", 2, "output limit")):
        with tempfile.TemporaryDirectory() as directory:
            policy = _policy(Path(directory))
            worker = policy.worker(str(policy.workspace), "edit", None, 30)
            process = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            with mock.patch.object(type(policy), "worker", return_value=worker), \
                    mock.patch.object(worker, "start", return_value=process), \
                    mock.patch.object(docker_git, "_TIMEOUT", timeout), \
                    mock.patch.object(docker_git, "_RESPONSE_BYTES", 1024):
                try:
                    docker_git.run_operation(policy, str(policy.workspace), "diff", "session",
                                             "refs/indiecode/session/0001")
                except SandboxError as error:
                    assert expected in str(error), error
                else:
                    assert False, "checkpoint worker exceeded its limit"
            assert process.poll() is not None
            assert not worker.files.exists()


def docker_checkpoint_lifecycle():
    gateway = subprocess.check_output(
        ["docker", "network", "inspect", "--format", "{{(index .IPAM.Config 0).Gateway}}", "bridge"],
        text=True,
    ).strip()

    class EditingProvider(FakeOpenAI):
        def __init__(self):
            self.requests = []
            self.server = http.server.ThreadingHTTPServer((gateway, 0), self._handler())
            self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

        def _handler(self):
            class Handler(super()._handler()):
                def _answer(self, payload, content, tool_call=None):
                    if tool_call and tool_call["id"] == "call_quick":
                        tool_call["function"]["arguments"] = json.dumps({
                            "command": "printf 'after\\n' > tracked.txt; printf 'new\\n' > added.txt"})
                    super()._answer(payload, content, tool_call)
            return Handler

    with tempfile.TemporaryDirectory() as directory, EditingProvider() as provider:
        root = Path(directory)
        workspace, home = root / "workspace", root / "home"
        repo = workspace / "repo"
        repo.mkdir(parents=True)
        home.mkdir()
        policy = _docker_policy(workspace, home, network="bridge")

        def git(*args):
            subprocess.run(["git", "-C", str(repo), *args], check=True, stdout=subprocess.DEVNULL)

        tracked = repo / "tracked.txt"
        tracked.write_text("committed\n")
        git("init", "-q")
        git("add", "tracked.txt")
        git("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "initial")
        git("update-ref", "refs/indiecode/unrelated/0001", "HEAD")
        tracked.write_text("staged\n")
        git("add", "tracked.txt")
        tracked.write_text("before\n")
        (repo / "existing.txt").write_text("existing\n")
        index = (repo / ".git/index").read_bytes()
        head = (repo / ".git/HEAD").read_bytes()
        if os.geteuid() == 0:
            for path in (workspace, *workspace.rglob("*")):
                os.chown(path, policy.uid, policy.gid)

        configs = {"bridge": {"base_url": f"http://{gateway}:{provider.server.server_port}/v1",
                              "model": "fake-model", "api_key": "test-key"}}
        blocked = AssertionError("Docker API invoked Git on the server host")
        with mock.patch.object(h.STATE, "PROVIDERS", configs), \
                mock.patch.object(h.STATE, "ACTIVE_PROVIDER", "bridge"), \
                mock.patch("indiecode.server._git", side_effect=blocked), \
                mock.patch("indiecode.sessions._git", side_effect=blocked):
            server, port = _start_api_server(workspace_root=workspace, registry=RunRegistry(sandbox=policy))
            try:
                client = Client(f"http://127.0.0.1:{port}")
                run = client.run("run quick to edit the repo", cwd=str(repo), mode="yolo", wait=False)
                result = run.wait(timeout=20, poll_interval=0.1)
                assert result.status == "done" and result.diff_error is None, result
                assert "-before" in result.diff and "+after" in result.diff, result.diff
                assert "+new" in result.diff and "existing.txt" not in result.diff, result.diff
                ref = next(event["ref"] for event in run.stream_events() if event.get("type") == "checkpoint")
                try:
                    run.rewind("refs/indiecode/unrelated/0001")
                except urllib.error.HTTPError as error:
                    assert error.code == 400 and b"does not belong to this session" in error.read()
                else:
                    assert False, "rewind accepted a checkpoint outside the session"
                assert "rewound working tree" in run.rewind(1)["rewound"]
                assert tracked.read_text() == "before\n"
                assert (repo / "added.txt").read_text() == "new\n"
                assert "rewound working tree" in run.rewind()["rewound"]
                assert tracked.read_text() == "after\n"
                assert ref in run.rewind(ref)["rewound"]
                assert tracked.read_text() == "before\n"
                assert (repo / ".git/index").read_bytes() == index
                assert (repo / ".git/HEAD").read_bytes() == head
                plan = client.run("What is 2+2?", cwd=str(repo), mode="plan")
                assert plan.status == "done" and plan.diff == "" and plan.diff_error is None, plan
            finally:
                _stop_api_server(server)


if __name__ == "__main__":
    tests = [test_checkpoint_worker_has_no_agent_mounts_or_network,
             test_checkpoint_deadline_and_output_limit_cleanup]
    if os.environ.get("TEST_DOCKER_IMAGE"):
        tests.append(docker_checkpoint_lifecycle)
    for test in tests:
        test()
        print(f"  {test.__name__} OK", flush=True)
