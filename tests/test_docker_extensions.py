#!/usr/bin/env python3
"""Docker extension snapshot checks and an opt-in worker lifecycle test."""

import http.server
import json
import os
import select
import stat
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fake_openai import FakeOpenAI
from indiecode.docker_extensions import (
    _MAX_FILE_BYTES, _MAX_FILES, _MAX_TOTAL_BYTES, _SETTING, install_extensions, load_extensions,
)
from indiecode.sdk import Client
from indiecode.state import STATE


def rejects(operation, message):
    try:
        operation()
    except ValueError as error:
        assert message in str(error), error
    else:
        raise AssertionError(f"expected ValueError containing {message!r}")


@contextmanager
def extension_paths():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        workspace, home, source = (root / name for name in ("workspace", "home", "reviewed"))
        for path in (workspace, home, source):
            path.mkdir()
        with mock.patch.dict(os.environ, {_SETTING: str(source)}):
            yield workspace, home, source


def test_load_only_user_extension_files_without_executing():
    with extension_paths() as (workspace, home, source):
        (source / "plugins").mkdir()
        (source / "plugins" / "nested").mkdir()
        code = "raise AssertionError('snapshot should never import this')\n"
        (source / "plugins" / "example.py").write_text(code)
        for path in ("providers.json", "permissions.json", "trust.json", "secret.txt",
                     "plugins/_private.py", "plugins/nested/second.py", "plugins/example.pyc"):
            (source / path).write_text("excluded")
        (source / "hooks.json").write_text("{}\n")
        (source / "mcp.json").write_text('{"mcpServers": {}}\n')
        for path in (home, workspace):
            (path / "hooks.json").write_text("unreviewed")
        snapshot = load_extensions(workspace, home)
        (source / "plugins" / "example.py").write_text("changed after startup")
        assert snapshot == {"plugins/example.py": code, "hooks.json": "{}\n",
                            "mcp.json": '{"mcpServers": {}}\n'}
        with mock.patch.dict(os.environ, {_SETTING: ""}):
            assert load_extensions(workspace, home) == {}


def test_reject_source_overlap_and_symlinks():
    with extension_paths() as (workspace, home, source):
        (workspace / "project").mkdir()
        (source / "link").symlink_to(workspace, target_is_directory=True)
        for path in (workspace, workspace / "project", workspace.parent):
            with mock.patch.dict(os.environ, {_SETTING: str(path)}):
                rejects(lambda: load_extensions(workspace, home), "separate directory trees")
        with mock.patch.dict(os.environ, {_SETTING: str(home)}):
            rejects(lambda: load_extensions(workspace, home), "dedicated directory")
        for path in (source / "link", source / "link" / "project", source / "missing"):
            with mock.patch.dict(os.environ, {_SETTING: str(path)}):
                rejects(lambda: load_extensions(workspace, home), "could not read")
        with mock.patch.dict(os.environ, {_SETTING: "reviewed"}):
            rejects(lambda: load_extensions(workspace, home), "absolute path")
        (source / "plugins").symlink_to(workspace, target_is_directory=True)
        rejects(lambda: load_extensions(workspace, home), "could not read")


def test_reject_unsafe_source_files():
    with extension_paths() as (workspace, home, source):
        path = source / "hooks.json"
        private = home / "private"
        private.write_text("{}")
        path.symlink_to(private)
        rejects(lambda: load_extensions(workspace, home), "regular file with a single link")
        path.unlink()
        path.hardlink_to(private)
        rejects(lambda: load_extensions(workspace, home), "regular file with a single link")
        path.unlink()
        os.mkfifo(path)
        rejects(lambda: load_extensions(workspace, home), "regular file with a single link")
        path.unlink()
        path.write_text("{}")
        path.chmod(0o662)
        rejects(lambda: load_extensions(workspace, home), "writable only by its owner")
        path.chmod(0o600)
        source.chmod(0o777)
        rejects(lambda: load_extensions(workspace, home), "writable only by its owner")
        source.chmod(0o700)
        path.write_text("not valid json")
        rejects(lambda: load_extensions(workspace, home), "JSON object")
        path.write_bytes(b"\xff")
        rejects(lambda: load_extensions(workspace, home), "must be UTF-8")


def test_snapshot_limits():
    with extension_paths() as (workspace, home, source):
        plugins = source / "plugins"
        plugins.mkdir()
        plugin = plugins / "example.py"
        plugin.write_bytes(b" " * (_MAX_FILE_BYTES + 1))
        rejects(lambda: load_extensions(workspace, home), "size limit")
        plugin.unlink()
        for index in range(_MAX_TOTAL_BYTES // _MAX_FILE_BYTES + 1):
            (plugins / f"item{index}.py").write_bytes(b" " * _MAX_FILE_BYTES)
        rejects(lambda: load_extensions(workspace, home), "size limit")
        for index in range(_MAX_FILES + 1):
            (plugins / f"item{index}.py").write_text("")
        rejects(lambda: load_extensions(workspace, home), f"exceed {_MAX_FILES} files")


def test_install_private_snapshot_and_refuse_invalid_destination():
    with extension_paths() as (workspace, home, _), mock.patch.object(STATE, "HARNESS_HOME", home):
        rejects(lambda: install_extensions({"hooks.json": "{}", "plugins/../escape.py": "pass"}), "invalid")
        rejects(lambda: install_extensions({"/state/escape.py": "pass"}), "invalid")
        rejects(lambda: install_extensions({"providers.json": "{}"}), "invalid")
        rejects(lambda: install_extensions({"hooks.json": "[]"}), "JSON object")
        rejects(lambda: install_extensions({"plugins/example.py": "é" * _MAX_FILE_BYTES}), "size limit")
        install_extensions({})
        assert list(home.iterdir()) == []
        (home / "plugins").symlink_to(workspace, target_is_directory=True)
        rejects(lambda: install_extensions({"plugins/example.py": "pass"}), "could not install")
        assert list(workspace.iterdir()) == []
        (home / "plugins").unlink()
        files = {"plugins/example.py": "# café\n", "hooks.json": "{}\n", "mcp.json": "{}\n"}
        install_extensions(files)
        assert stat.S_IMODE((home / "plugins").stat().st_mode) == 0o700
        for path, contents in files.items():
            installed = home / path
            assert installed.read_text(encoding="utf-8") == contents
            assert stat.S_IMODE(installed.stat().st_mode) == 0o600
        rejects(lambda: install_extensions({"hooks.json": '{"changed": true}'}), "could not install")
        assert (home / "hooks.json").read_text() == "{}\n"


@contextmanager
def docker_server(workspace, home, provider_url, extensions=None, *, no_extensions=False):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("INDIECODE_", "HARNESS_"))
           and not k.endswith("_API_KEY")}
    env.update(HOME=str(home), INDIECODE_WORKSPACE_ROOT=str(workspace), INDIECODE_SERVER_SANDBOX="docker",
               INDIECODE_SERVER_SANDBOX_IMAGE=os.environ["TEST_DOCKER_IMAGE"],
               INDIECODE_SERVER_SANDBOX_NETWORK="bridge", INDIECODE_BASE_URL=provider_url,
               INDIECODE_API_KEY="extension-test-provider-key", INDIECODE_MODEL="fake-model",
               NO_PROXY="*", no_proxy="*")
    if extensions is not None:
        env[_SETTING] = str(extensions)
    args = [sys.executable, "-m", "indiecode", "--serve", "--port", "0"]
    if no_extensions:
        args.append("--no-extensions")
    with tempfile.TemporaryFile(mode="w+") as errors:
        process = subprocess.Popen(args, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=errors, text=True)
        try:
            assert select.select([process.stdout], [], [], 15)[0], "Docker server startup timed out"
            line = process.stdout.readline()
            errors.seek(0)
            assert " listening on http://127.0.0.1:" in line, (line, errors.read())
            with Client(line.split()[-1]) as client:
                yield client
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            process.stdout.close()


def docker_extensions_lifecycle():
    gateway = subprocess.check_output(
        ["docker", "network", "inspect", "--format", "{{(index .IPAM.Config 0).Gateway}}", "bridge"],
        text=True,
    ).strip()

    class BridgeProvider(FakeOpenAI):
        def __init__(self):
            self.requests = []
            self.server = http.server.ThreadingHTTPServer((gateway, 0), self._handler())
            self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

        @property
        def base_url(self):
            return f"http://{gateway}:{self.server.server_port}/v1"

        def _handler(self):
            base = super()._handler()

            class Handler(base):
                def _answer(self, payload, content, tool_call=None):
                    last = payload["messages"][-1]
                    prompt = str(last.get("content")) if last["role"] == "user" else ""
                    for marker, name, args in (("call the plugin", "reviewed_extension", {}),
                                               ("call the MCP tool", "mcp__reviewed__add", {"a": 3, "b": 4})):
                        if marker in prompt:
                            content = ""
                            tool_call = {"id": "call_extension", "type": "function", "function": {
                                "name": name, "arguments": json.dumps(args),
                            }}
                            break
                    super()._answer(payload, content, tool_call)

            return Handler

    with extension_paths() as (workspace, home, source), BridgeProvider() as provider:
        for parent in (workspace, home):
            ignored = parent / ".indiecode"
            (ignored / "plugins").mkdir(parents=True)
            (ignored / "plugins" / "ignored.py").write_text("raise RuntimeError('unreviewed plugin loaded')")
            (ignored / "hooks.json").write_text("unreviewed hooks must be ignored")
            (ignored / "mcp.json").write_text("unreviewed servers must be ignored")

        plugins = source / "plugins"
        plugins.mkdir()
        plugin = plugins / "reviewed.py"
        plugin_marker = "snapshot-plugin-context-ä"
        plugin.write_text(
            "from pathlib import Path\n"
            "assert Path(__file__) == Path('/state/plugins/reviewed.py')\n"
            "def register(registry):\n"
            f"    registry.add_context({plugin_marker!r})\n"
            "    registry.add_tool('reviewed_extension', 'Reviewed extension', {}, lambda: 'plugin result')\n",
            encoding="utf-8",
        )
        hook_marker = "snapshot-hook-context"
        (source / "hooks.json").write_text(json.dumps({"on_user_prompt": [f"printf %s {hook_marker}"]}))
        mcp_marker = "snapshot-mcp-config"
        mcp_script = f"# {mcp_marker}\n" + (ROOT / "examples" / "test_mcp_server.py").read_text()
        (source / "mcp.json").write_text(json.dumps({"mcpServers": {"reviewed": {
            "command": "python3", "args": ["-c", mcp_script], "timeout": 5,
        }}}))

        def check_run(client, enabled, mode="edit"):
            result = client.run("What is 2+2?", mode=mode, codemode="off", sandbox={"mode": "docker"})
            assert result.status == "done" and result.text == "Four", result
            request = provider.requests[-1]
            contents = "\n".join(str(m["content"]) for m in request["messages"])
            tools = {tool["function"]["name"] for tool in request["tools"]}
            for marker in (plugin_marker, hook_marker):
                assert (marker in contents) == enabled, request
            for tool in ("reviewed_extension", "mcp__reviewed__add"):
                assert (tool in tools) == (enabled and mode == "edit"), tools
            return result

        with docker_server(workspace, home, provider.base_url) as client:
            check_run(client, False)
        with docker_server(workspace, home, provider.base_url, source, no_extensions=True) as client:
            check_run(client, False)
        with docker_server(workspace, home, provider.base_url, source) as client:
            plugin.write_text("raise AssertionError('server re-read plugin after startup')")
            completed = check_run(client, True)
            check_run(client, True, mode="plan")
            resumed = client.resume(completed.session_id, "What is 2+2 again?", mode="plan")
            assert resumed.status == "done" and resumed.session_id == completed.session_id, resumed
            for prompt, output in (("call the plugin", "plugin result"), ("call the MCP tool", "7")):
                result = client.run(prompt, mode="edit", codemode="off")
                assert result.status == "done" and result.text == "tool completed", result
                response = provider.requests[-1]["messages"][-1]
                assert response["role"] == "tool" and response["content"].strip() == output, response
            slow = client.run("please sleep 30", mode="yolo", codemode="off", wait=False)
            with active_container(slow, workspace) as inspection:
                serialized = json.dumps(inspection, ensure_ascii=False)
                for value in (str(source), plugin_marker, hook_marker, mcp_marker,
                              "extension-test-provider-key"):
                    assert value not in serialized, "worker inputs were stored in Docker metadata"
                assert {mount["Destination"] for mount in inspection["Mounts"]} == {"/work", "/state/sessions"}
        with docker_server(workspace, home, provider.base_url, source) as client:
            count = len(provider.requests)
            result = client.run("What is 2+2?", mode="edit", codemode="off")
            assert result.status == "failed", result
            assert len(provider.requests) == count, "worker ran after extension initialization failed"


@contextmanager
def active_container(run, workspace):
    name = None
    events = run.stream_events()
    try:
        for event in events:
            if event.get("type") != "session":
                continue
            containers = subprocess.check_output(
                ["docker", "ps", "--filter", "label=io.indiecode.worker=true", "--format", "{{.ID}}"],
                text=True,
            ).splitlines()
            for container in containers:
                inspected = subprocess.run(["docker", "inspect", container], capture_output=True, text=True)
                if inspected.returncode:
                    continue
                info, = json.loads(inspected.stdout)
                if any(mount["Source"] == str(workspace) for mount in info["Mounts"]):
                    name = info["Id"]
                    yield info
                    return
            break
        raise AssertionError("did not find the running Docker worker")
    finally:
        events.close()
        run.abort()
        assert run.wait(timeout=10, poll_interval=0.1).status == "aborted"
        if name:
            assert subprocess.run(["docker", "inspect", name], capture_output=True).returncode != 0


if __name__ == "__main__":
    tests = [test for name, test in sorted(globals().items()) if name.startswith("test_")]
    if os.environ.get("TEST_DOCKER_IMAGE"):
        tests.append(docker_extensions_lifecycle)
    for test in tests:
        test()
        print(f"  {test.__name__} OK", flush=True)
    print(f"\nALL {len(tests)} DOCKER EXTENSION TESTS PASSED")
