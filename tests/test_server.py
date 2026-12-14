#!/usr/bin/env python3
"""Integration tests for the indiecode server + SDK (isolated worker processes)."""

import http.server
import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import indiecode as h
from fake_openai import FakeOpenAI
from indiecode.sandbox import SandboxError
from indiecode.server import Run, RunRegistry, _HTTPServer, _run_worker, _sessions, cli_main, serve
from indiecode.sdk import Client


def _start_api_server(*, keys=(), workspace_root=None, registry=None):
    server = _HTTPServer("127.0.0.1", 0, set(keys), Path(workspace_root or h.CWD).resolve(),
                         registry or RunRegistry(), set())
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    return server, port


def _stop_api_server(server):
    server.registry.drain(0)
    server.shutdown()
    server.server_close()


def test_server_health_and_models():
    """Server starts, health check works, and /v1/models auto-loads providers if empty."""
    old_home, old_cwd = h.HARNESS_HOME, h.CWD
    old_provs, old_active = dict(h.PROVIDERS), h.ACTIVE_PROVIDER
    try:
        with tempfile.TemporaryDirectory() as d:
            h.STATE.HARNESS_HOME = Path(d)
            h.STATE.CWD = Path(d)
            h.PROVIDERS.clear()

            server, port = _start_api_server()
            try:
                client = Client(f"http://127.0.0.1:{port}")
                health = client.health()
                assert health["status"] == "ok" and health["version"] == h.__version__
                models = client.models()
                assert any(m["provider"] == "env" for m in models), models
            finally:
                _stop_api_server(server)
    finally:
        h.STATE.HARNESS_HOME, h.STATE.CWD = old_home, old_cwd
        h.PROVIDERS.clear(); h.PROVIDERS.update(old_provs)
        if old_active in h.PROVIDERS:
            h.set_active_provider(old_active)


def test_run_lifecycle_usage_and_sse_fanout():
    """Create a run in an isolated worker, capture usage, and stream SSE to multiple subscribers."""
    old_home, old_cwd, old_sess = h.HARNESS_HOME, h.CWD, h.SESSION_DIR
    old_base, old_key, old_model = h.BASE_URL, h.API_KEY, h.MODEL
    try:
        with tempfile.TemporaryDirectory() as d, FakeOpenAI() as fake:
            h.STATE.HARNESS_HOME = Path(d)
            h.STATE.CWD = Path(d)
            h.STATE.SESSION_DIR = Path(d) / "sessions"
            h.STATE.BASE_URL = fake.base_url
            h.STATE.API_KEY = "test-key"
            h.STATE.MODEL = "fake-model"

            server, port = _start_api_server()
            try:
                client = Client(f"http://127.0.0.1:{port}")
                run = client.run("What is 2+2?", cwd=str(d), wait=False)

                # Two concurrent SSE subscribers must both see run_finished cleanly
                sub_events = [[], []]
                def _consume(idx):
                    for ev in run.stream_events():
                        sub_events[idx].append(ev)
                        if ev.get("type") == "run_finished":
                            break
                t1 = threading.Thread(target=_consume, args=(0,), daemon=True)
                t2 = threading.Thread(target=_consume, args=(1,), daemon=True)
                t1.start(); t2.start()

                result = run.wait(timeout=30, poll_interval=0.1)
                t1.join(timeout=5); t2.join(timeout=5)

                assert result.status == "done", result
                assert "Four" in result.text, result.text
                assert result.session_id
                assert result.tokens_used == 15, result.tokens_used
                for evs in sub_events:
                    types = [e.get("type") for e in evs]
                    assert "run_finished" in types, types
                    assert types.count("done") <= 1, types
            finally:
                _stop_api_server(server)
    finally:
        h.STATE.HARNESS_HOME, h.STATE.CWD, h.STATE.SESSION_DIR = old_home, old_cwd, old_sess
        h.STATE.BASE_URL, h.STATE.API_KEY, h.STATE.MODEL = old_base, old_key, old_model


def test_run_cwd_none_and_invalid_routes():
    """SDK cwd=None falls back cleanly; malformed POST paths return 405 instead of 500/IndexError."""
    old_home, old_cwd, old_sess = h.HARNESS_HOME, h.CWD, h.SESSION_DIR
    old_base, old_key, old_model = h.BASE_URL, h.API_KEY, h.MODEL
    try:
        with tempfile.TemporaryDirectory() as d, FakeOpenAI() as fake:
            h.STATE.HARNESS_HOME = Path(d)
            h.STATE.CWD = Path(d)
            h.STATE.SESSION_DIR = Path(d) / "sessions"
            h.STATE.BASE_URL = fake.base_url
            h.STATE.API_KEY = "test-key"
            h.STATE.MODEL = "fake-model"

            server, port = _start_api_server()
            try:
                client = Client(f"http://127.0.0.1:{port}")
                res = client.run("What is 2+2?", cwd=None, wait=True, timeout=30)
                assert res.status == "done" and "Four" in res.text

                # POST /v1/runs/<id> (missing action segment) -> 405, not crash
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/runs/{res.id}",
                    data=b"{}", headers={"Content-Type": "application/json"}, method="POST",
                )
                try:
                    urllib.request.urlopen(req, timeout=5)
                    assert False, "expected 405"
                except urllib.error.HTTPError as e:
                    assert e.code == 405

                # POST /v1/sessions/<id> (missing action segment) -> 405
                req2 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/sessions/{res.session_id}",
                    data=b"{}", headers={"Content-Type": "application/json"}, method="POST",
                )
                try:
                    urllib.request.urlopen(req2, timeout=5)
                    assert False, "expected 405"
                except urllib.error.HTTPError as e:
                    assert e.code == 405
            finally:
                _stop_api_server(server)
    finally:
        h.STATE.HARNESS_HOME, h.STATE.CWD, h.STATE.SESSION_DIR = old_home, old_cwd, old_sess
        h.STATE.BASE_URL, h.STATE.API_KEY, h.STATE.MODEL = old_base, old_key, old_model


def test_concurrent_runs_isolate_secrets():
    """Per-run secrets live only in isolated worker subprocesses and never leak into parent env."""
    old_home, old_cwd, old_sess = h.HARNESS_HOME, h.CWD, h.SESSION_DIR
    old_base, old_key, old_model = h.BASE_URL, h.API_KEY, h.MODEL
    try:
        with tempfile.TemporaryDirectory() as d, FakeOpenAI() as fake:
            h.STATE.HARNESS_HOME = Path(d)
            h.STATE.CWD = Path(d)
            h.STATE.SESSION_DIR = Path(d) / "sessions"
            h.STATE.BASE_URL = fake.base_url
            h.STATE.API_KEY = "test-key"
            h.STATE.MODEL = "fake-model"

            server, port = _start_api_server()
            try:
                client = Client(f"http://127.0.0.1:{port}")
                r1 = client.run("What is 2+2?", cwd=str(d), secrets={"TEST_SECRET_A": "alpha"}, wait=False)
                r2 = client.run("What is 2+2?", cwd=str(d), secrets={"TEST_SECRET_B": "beta"}, wait=False)
                res1 = r1.wait(timeout=30, poll_interval=0.1)
                res2 = r2.wait(timeout=30, poll_interval=0.1)
                assert res1.status == "done" and res2.status == "done"
                assert "TEST_SECRET_A" not in os.environ
                assert "TEST_SECRET_B" not in os.environ
            finally:
                _stop_api_server(server)
    finally:
        h.STATE.HARNESS_HOME, h.STATE.CWD, h.STATE.SESSION_DIR = old_home, old_cwd, old_sess
        h.STATE.BASE_URL, h.STATE.API_KEY, h.STATE.MODEL = old_base, old_key, old_model


def test_run_abort_and_steer():
    """Abort terminates a running worker cleanly via SIGTERM without blocking the HTTP response."""
    old_home, old_cwd, old_sess = h.HARNESS_HOME, h.CWD, h.SESSION_DIR
    old_base, old_key, old_model = h.BASE_URL, h.API_KEY, h.MODEL
    try:
        with tempfile.TemporaryDirectory() as d, FakeOpenAI() as fake:
            h.STATE.HARNESS_HOME = Path(d)
            h.STATE.CWD = Path(d)
            h.STATE.SESSION_DIR = Path(d) / "sessions"
            h.STATE.BASE_URL = fake.base_url
            h.STATE.API_KEY = "test-key"
            h.STATE.MODEL = "fake-model"

            server, port = _start_api_server()
            try:
                client = Client(f"http://127.0.0.1:{port}")
                run = client.run("please sleep 30", cwd=str(d), mode="yolo", wait=False)
                # Wait until worker is running
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if client._get(f"/v1/runs/{run.id}")["status"] == "running":
                        break
                    time.sleep(0.1)
                run.steer("hurry up")
                t0 = time.monotonic()
                run.abort()
                assert time.monotonic() - t0 < 2.0, "abort HTTP call blocked"
                res = run.wait(timeout=15, poll_interval=0.1)
                assert res.status == "aborted", res
            finally:
                _stop_api_server(server)
    finally:
        h.STATE.HARNESS_HOME, h.STATE.CWD, h.STATE.SESSION_DIR = old_home, old_cwd, old_sess
        h.STATE.BASE_URL, h.STATE.API_KEY, h.STATE.MODEL = old_base, old_key, old_model


def test_session_resume():
    """Resume a session across two isolated worker runs via the API."""
    old_home, old_cwd, old_sess = h.HARNESS_HOME, h.CWD, h.SESSION_DIR
    old_base, old_key, old_model = h.BASE_URL, h.API_KEY, h.MODEL
    try:
        with tempfile.TemporaryDirectory() as d, FakeOpenAI() as fake:
            h.STATE.HARNESS_HOME = Path(d)
            h.STATE.CWD = Path(d)
            h.STATE.SESSION_DIR = Path(d) / "sessions"
            h.STATE.BASE_URL = fake.base_url
            h.STATE.API_KEY = "test-key"
            h.STATE.MODEL = "fake-model"

            server, port = _start_api_server()
            try:
                client = Client(f"http://127.0.0.1:{port}")
                result1 = client.run("First prompt", cwd=str(d), wait=True, timeout=30)
                assert result1.status == "done" and result1.session_id
                result2 = client.resume(result1.session_id, "What is 2+2?", cwd=str(d), wait=True)
                assert result2.status == "done"
                assert "Four" in result2.text
                assert result2.session_id == result1.session_id
            finally:
                _stop_api_server(server)
    finally:
        h.STATE.HARNESS_HOME, h.STATE.CWD, h.STATE.SESSION_DIR = old_home, old_cwd, old_sess
        h.STATE.BASE_URL, h.STATE.API_KEY, h.STATE.MODEL = old_base, old_key, old_model


def test_auth_required_and_fail_closed():
    """API key auth blocks unauthorized requests, and missing --api-key-file fails closed."""
    try:
        serve(host="127.0.0.1", port=0, api_key_file="/nonexistent/indiecode/keys.txt")
        assert False, "expected SystemExit on missing api_key_file"
    except SystemExit as e:
        assert "not found" in str(e)

    with mock.patch.dict(os.environ, {"INDIECODE_SERVER_API_KEY_FILE": ""}):
        try:
            serve(host="0.0.0.0", port=0)
            assert False, "expected SystemExit on unauthenticated non-loopback bind"
        except SystemExit as e:
            assert "requires" in str(e)

    server, port = _start_api_server(keys={"secret-key-123"})
    try:
        client = Client(f"http://127.0.0.1:{port}")
        try:
            client.health()
            assert False, "should have raised 401"
        except urllib.error.HTTPError as e:
            assert e.code == 401

        client = Client(f"http://127.0.0.1:{port}", api_key="secret-key-123")
        assert client.health()["status"] == "ok"
    finally:
        _stop_api_server(server)


def test_wrapper_cli_and_clean_sigterm():
    """Top-level server.py & sdk.py wrappers parse CLI flags and server exits cleanly on SIGTERM."""
    r_sdk = subprocess.run([sys.executable, str(ROOT / "sdk.py"), "--help"],
                           capture_output=True, text=True, timeout=10)
    assert r_sdk.returncode == 0 and "--server" in r_sdk.stdout, (r_sdk.returncode, r_sdk.stdout, r_sdk.stderr)

    r_srv = subprocess.run([sys.executable, str(ROOT / "server.py"), "--help"],
                           capture_output=True, text=True, timeout=10)
    assert r_srv.returncode == 0 and "--api-key-file" in r_srv.stdout, (r_srv.returncode, r_srv.stdout, r_srv.stderr)
    assert "--no-extensions" in r_srv.stdout and "--no-checkpoint" in r_srv.stdout, r_srv.stdout

    # Pick an ephemeral port and verify server.py starts and exits cleanly on SIGTERM (no deadlock)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]

    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "server.py"), "--sandbox", "process", "--host", "127.0.0.1", "--port", str(free_port)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 5
        ready = False
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{free_port}/v1/health", timeout=1) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.1)
        assert ready, "server.py did not become healthy"
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=5)
        assert rc == 0, f"expected clean exit 0 on SIGTERM, got {rc}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)


def test_sse_ring_buffer_bound_and_last_event_id():
    """Run.events is capped at 500 entries and SSE honors Last-Event-ID without replaying old events."""
    r = Run("run_ring_test", "p", ".")
    for i in range(600):
        r.emit({"type": "tick", "n": i})
    assert len(r.events) == 500
    assert r.events[0][0] == 101 and r.events[-1][0] == 600
    r.status = "done"

    registry = RunRegistry()
    registry._runs[r.id] = r
    server, port = _start_api_server(registry=registry)
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/runs/{r.id}/events",
            headers={"Last-Event-ID": "598"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8", "replace")
        # Only events 599, 600, and run_finished should appear (not 597 or 598)
        assert "id: 599\n" in raw and "id: 600\n" in raw
        assert "id: 598\n" not in raw and "id: 597\n" not in raw
        assert '"run_finished"' in raw

        client = Client(f"http://127.0.0.1:{port}")
        events = list(client._stream_events(r.id, last_event_id=98))
        assert events[0] == {"type": "event_gap", "after_event_id": 98, "next_event_id": 101}
        assert events[1] == {"type": "tick", "n": 100}
        assert events[-1]["type"] == "run_finished"
    finally:
        _stop_api_server(server)


def test_sdk_sse_reconnects_after_last_complete_event():
    cursors = []

    class DropOnce(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            cursor = self.headers.get("Last-Event-ID")
            cursors.append(cursor)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if cursor == "5":
                self.wfile.write(b'id: 6\ndata: {"type":"tick","n":6}\n\nid: 7\ndata: {"type":"tick"}\n')
            else:
                self.wfile.write(b'id: 7\ndata: {"type":"tick",\ndata: "n":7}\n\n'
                                 b'data: {"type":"run_finished","status":"done"}\n\n')

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), DropOnce)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = Client(f"http://127.0.0.1:{server.server_port}")
        events = list(client._stream_events("run_reconnect", last_event_id=5))
        assert cursors == ["5", "6"], cursors
        assert events == [{"type": "tick", "n": 6}, {"type": "tick", "n": 7},
                          {"type": "run_finished", "status": "done"}], events
    finally:
        server.shutdown()
        server.server_close()


def test_server_deployment_config_and_sdk_cli_failure():
    with tempfile.TemporaryDirectory() as tmp, FakeOpenAI() as fake:
        base = Path(tmp)
        workspace = base / "work"
        workspace.mkdir()
        project = workspace / "project"
        project.mkdir()
        (workspace / "escape").symlink_to(base, target_is_directory=True)
        home = base / "state"
        home.mkdir()
        (home / "providers.json").write_text(json.dumps({
            "scripted": {"default": True, "base_url": fake.base_url,
                         "model": "provider-default", "api_key": "provider-test-key"},
        }))
        key_file = base / "keys"
        key_file.write_text("# deployment credentials\nserver-test-key\n")
        env = {**os.environ,
               "INDIECODE_HOME": str(home),
               "INDIECODE_WORKSPACE_ROOT": str(workspace),
               "INDIECODE_SERVER_API_KEY_FILE": str(key_file),
               "INDIECODE_SERVER_SANDBOX": "process",
               "INDIECODE_BASE_URL": fake.base_url,
               "INDIECODE_MODEL": "fake-model",
               "INDIECODE_API_KEY": "provider-test-key",
               "INDIECODE_SERVER_API_KEY": "server-test-key"}
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "server.py"), "--host", "0.0.0.0", "--port", "0"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            assert select.select([proc.stdout], [], [], 5)[0], "server did not start"
            startup = proc.stdout.readline().strip()
            assert "listening on" in startup, startup
            port = int(startup.rsplit(":", 1)[-1])
            url = f"http://127.0.0.1:{port}"
            for probe, status in (("livez", "ok"), ("readyz", "ready")):
                with urllib.request.urlopen(f"{url}/{probe}", timeout=2) as response:
                    assert json.load(response) == {"status": status}
            cli = [sys.executable, str(ROOT / "sdk.py"), "--server", url]
            health = subprocess.run(cli, env=env, capture_output=True, text=True, timeout=10)
            assert health.returncode == 0 and json.loads(health.stdout)["status"] == "ok", health
            unauthorized = subprocess.run(cli + ["--api-key", "wrong"], env=env,
                                          capture_output=True, text=True, timeout=10)
            assert unauthorized.returncode == 1 and "401" in unauthorized.stderr, unauthorized
            client = Client(url, api_key=env["INDIECODE_SERVER_API_KEY"])
            default = client.run("What is 2+2?", cwd="project")
            assert default.status == "done" and fake.requests[-1]["model"] == "provider-default", default
            (project / "inside.txt").write_text("attached content")
            (project / "outside.png").symlink_to(key_file)
            prompt = "Explain @inside.txt @outside.png @../../keys"
            attachments = client.run(prompt, cwd="project", mode="plan")
            content = fake.requests[-1]["messages"][-1]["content"]
            assert attachments.status == "done" and isinstance(content, str)
            assert "attached content" in content and "@outside.png @../../keys" in content
            assert "server-test-key" not in content
            overridden = client.run("What is 2+2?", cwd="project", model="request-model")
            assert overridden.status == "done" and fake.requests[-1]["model"] == "request-model", overridden
            for invalid in (str(base), "..", "escape"):
                try:
                    client.run("What is 2+2?", cwd=invalid, wait=False)
                    assert False, f"accepted cwd {invalid} outside the workspace"
                except urllib.error.HTTPError as error:
                    assert error.code == 400, error

            # Start a slow run through the CLI, then abort through the SDK.
            worker = subprocess.Popen(cli + ["please sleep 30", "--cwd", "project", "--mode", "yolo"],
                                      env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    runs = client.runs(status="running")
                    if runs:
                        break
                    time.sleep(0.05)
                assert runs and runs[0]["cwd"] == str(project), runs
                client._post(f'/v1/runs/{runs[0]["id"]}/abort', {})
                _, stderr = worker.communicate(timeout=15)
                assert worker.returncode == 1 and "aborted" in stderr, stderr
            finally:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate(timeout=5)

            timed = client.run("please sleep 30", cwd="project", mode="yolo", timeout=1)
            assert timed.status == "failed" and timed.reason == "timeout", timed
        finally:
            proc.terminate()
            _, stderr = proc.communicate(timeout=10)
            assert proc.returncode == 0, stderr


def test_server_metrics_and_readiness_track_worker_queue():
    active = threading.Event()
    proceed = threading.Event()

    def worker(run):
        if run.prompt == "first":
            run.status = "running"
            active.set()
            assert proceed.wait(5)
            run.finish("done")
        else:
            run.finish("failed", "test failure")

    registry = RunRegistry(max_concurrent=1, max_pending=1, max_completed=1)
    with mock.patch("indiecode.server._run_worker", side_effect=worker):
        server, port = _start_api_server(registry=registry)
        url = f"http://127.0.0.1:{port}"
        client = Client(url)
        try:
            client.run("first", wait=False)
            assert active.wait(2)
            client.run("second", wait=False)
            try:
                client.run("third", wait=False)
                assert False, "accepted a run after the queue reached capacity"
            except urllib.error.HTTPError as error:
                assert error.code == 429, error
            with urllib.request.urlopen(f"{url}/v1/metrics", timeout=2) as response:
                metrics = response.read().decode()
            assert "indiecode_active_runs 1\n" in metrics, metrics
            assert "indiecode_queue_depth 1\n" in metrics, metrics

            proceed.set()
            registry.drain(timeout=5)
            try:
                client._get("/readyz")
                assert False, "draining server still reported ready"
            except urllib.error.HTTPError as error:
                assert error.code == 503, error
            assert client._get("/livez")["status"] == "ok"
            with urllib.request.urlopen(f"{url}/v1/metrics", timeout=2) as response:
                metrics = response.read().decode()
            assert "indiecode_active_runs 0\n" in metrics, metrics
            assert "indiecode_queue_depth 0\n" in metrics, metrics
            assert 'indiecode_runs_finished_total{outcome="done"} 1\n' in metrics, metrics
            assert 'indiecode_runs_finished_total{outcome="failed"} 1\n' in metrics, metrics
            assert 'indiecode_runs_finished_total{outcome="aborted"} 0\n' in metrics, metrics
            assert 'indiecode_runs_total{status="done"}' not in metrics, metrics
        finally:
            proceed.set()
            _stop_api_server(server)


def test_sandbox_assertion_cannot_change_worker_policy():
    server, port = _start_api_server()
    try:
        client = Client(f"http://127.0.0.1:{port}")
        assert client.health()["sandbox"] == "process"
        for request, code in (({"sandbox": {"mode": "docker"}}, 409),
                              ({"sandbox": {"mode": "process"}}, 400),
                              ({"sandbox": {"network": "host"}}, 400),
                              ({"resources": {"memory": 1}}, 400)):
            try:
                client.run("test", wait=False, **request)
                assert False, "accepted a request that could change worker policy"
            except urllib.error.HTTPError as error:
                assert error.code == code, error
        assert client.runs() == []
    finally:
        _stop_api_server(server)


def test_sessions_fail_closed_on_invalid_or_missing_headers():
    old_sess = h.SESSION_DIR
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            outside = Path(tmp) / "outside"
            sessions = Path(tmp) / "sessions"
            for d in (root, outside, sessions):
                d.mkdir()
            h.STATE.SESSION_DIR = sessions
            (sessions / "valid.jsonl").write_text(json.dumps({"type": "header", "cwd": str(root)}) + "\n")
            (sessions / "missing_cwd.jsonl").write_text(json.dumps({"type": "header"}) + "\n")
            (sessions / "empty_cwd.jsonl").write_text(json.dumps({"type": "header", "cwd": "  "}) + "\n")
            (sessions / "int_cwd.jsonl").write_text(json.dumps({"type": "header", "cwd": 123}) + "\n")
            (sessions / "rel_cwd.jsonl").write_text(json.dumps({"type": "header", "cwd": "."}) + "\n")
            (sessions / "wrong_type.jsonl").write_text(json.dumps({"type": "message", "cwd": str(root)}) + "\n")
            (sessions / "list_line.jsonl").write_text(json.dumps(["header"]) + "\n")
            (sessions / "corrupt.jsonl").write_text("not-json\n")
            (sessions / "empty.jsonl").write_text("")
            (sessions / "outside.jsonl").write_text(json.dumps({"type": "header", "cwd": str(outside)}) + "\n")
            found = [p.name for _, p in _sessions(root)]
            assert found == ["valid.jsonl"], found
    finally:
        h.STATE.SESSION_DIR = old_sess


def test_run_worker_session_id_and_usage_hardening():
    import io

    class FakeProc:
        def __init__(self, events, rc=0):
            self.pid = 99999999
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("".join(json.dumps(e) + "\n" for e in events))
            self.stderr = io.StringIO("")
            self._rc = rc
        def poll(self):
            return self._rc
        def wait(self):
            return self._rc

    with tempfile.TemporaryDirectory() as tmp:
        cwd = str(Path(tmp).resolve())
        # 1. Resumed run never mutates session_id and fails on mismatched worker session_id.
        resumed = Run("run_resumed", "hi", cwd, session_id="orig_session")
        proc = FakeProc([
            {"type": "session", "session_id": "hijacked_session"},
            {"type": "done", "result": "ok"},
        ])
        with mock.patch("indiecode.server.subprocess.Popen", return_value=proc):
            _run_worker(resumed)
        assert resumed.session_id == "orig_session", resumed.session_id
        assert resumed.status == "failed", resumed.status

        # 2. Invalid session_id is ignored; malformed/non-finite cost_usd never crashes worker.
        fresh = Run("run_usage", "hi", cwd)
        proc2 = FakeProc([
            {"type": "session", "session_id": "../escape"},
            {"type": "session", "session_id": "valid_stem_1"},
            {"type": "usage", "total_tokens": "bad", "cost_usd": "not-a-number"},
            {"type": "usage", "total_tokens": -5, "cost_usd": "nan"},
            {"type": "usage", "cost_usd": "inf"},
            {"type": "usage", "cost_usd": True},
            {"type": "usage", "cost_usd": {"nested": 1}},
            {"type": "usage", "total_tokens": 42, "cost_usd": 0.25},
            {"type": "done", "result": "ok"},
        ])
        with mock.patch("indiecode.server.subprocess.Popen", return_value=proc2):
            _run_worker(fresh)
        assert fresh.status == "done", (fresh.status, fresh.error)
        assert fresh.session_id == "valid_stem_1", fresh.session_id
        assert fresh.tokens_used == 42 and fresh.cost_usd == 0.25, (fresh.tokens_used, fresh.cost_usd)

        # 3. Fresh sandbox run resets session_id=None when container.save_session raises.
        class FakeContainer:
            removal_error = None
            def start(self):
                return FakeProc([
                    {"type": "session", "session_id": "victim_existing"},
                    {"type": "done", "result": "ok"},
                ])
            def save_session(self, sid):
                assert sid == "victim_existing"
                raise SandboxError("could not persist the Docker worker session: File exists")
            def remove(self): pass
            def close(self): pass

        class FakeSandbox:
            def worker(self, *_args):
                return FakeContainer()

        sandbox_run = Run("run_sbx", "hi", cwd, sandbox=FakeSandbox())
        with mock.patch("indiecode.server._sandbox_payload", return_value="{}\n"):
            _run_worker(sandbox_run)
        assert sandbox_run.status == "failed" and sandbox_run.reason == "sandbox_error", sandbox_run.to_dict()
        assert sandbox_run.session_id is None, sandbox_run.session_id


def test_server_cli_flags_disable_extensions_and_checkpoints():
    old_ext, old_ckpt = h.STATE.NO_EXTENSIONS, h.STATE.CHECKPOINTS_ENABLED
    try:
        h.STATE.NO_EXTENSIONS = False
        h.STATE.CHECKPOINTS_ENABLED = True
        with mock.patch("indiecode.server.serve") as mocked_serve:
            cli_main(["--sandbox", "process", "--no-extensions", "--no-checkpoint"])
        assert h.STATE.NO_EXTENSIONS is True
        assert h.STATE.CHECKPOINTS_ENABLED is False
        assert mocked_serve.call_count == 1
    finally:
        h.STATE.NO_EXTENSIONS = old_ext
        h.STATE.CHECKPOINTS_ENABLED = old_ckpt


if __name__ == "__main__":
    tests = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_")]
    for name, t in tests:
        t()
        print(f"  {name} OK")
    print(f"\nALL {len(tests)} SERVER TESTS PASSED")
