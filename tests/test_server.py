#!/usr/bin/env python3
"""Integration tests for the indiecode server + SDK (isolated worker processes)."""

import http.server
import json
import os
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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import indiecode as h
from fake_openai import FakeOpenAI
from indiecode.server import APIHandler, REGISTRY, serve
from indiecode.sdk import Client


def _start_api_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), APIHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, port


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
                server.shutdown()
                server.server_close()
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
                    for ev in client._stream_events(run.id):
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
                server.shutdown()
                server.server_close()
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
                server.shutdown()
                server.server_close()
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
                server.shutdown()
                server.server_close()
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
                server.shutdown()
                server.server_close()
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
                server.shutdown()
                server.server_close()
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

    APIHandler.API_KEYS = {"secret-key-123"}
    APIHandler.AUTH_ENABLED = True
    server, port = _start_api_server()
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
        APIHandler.AUTH_ENABLED = False
        APIHandler.API_KEYS = set()
        server.shutdown()
        server.server_close()


def test_wrapper_cli_and_clean_sigterm():
    """Top-level server.py & sdk.py wrappers parse CLI flags and server exits cleanly on SIGTERM."""
    r_sdk = subprocess.run([sys.executable, str(ROOT / "sdk.py"), "--help"],
                           capture_output=True, text=True, timeout=10)
    assert r_sdk.returncode == 0 and "--server" in r_sdk.stdout, (r_sdk.returncode, r_sdk.stdout, r_sdk.stderr)

    r_srv = subprocess.run([sys.executable, str(ROOT / "server.py"), "--help"],
                           capture_output=True, text=True, timeout=10)
    assert r_srv.returncode == 0 and "--api-key-file" in r_srv.stdout, (r_srv.returncode, r_srv.stdout, r_srv.stderr)

    # Pick an ephemeral port and verify server.py starts and exits cleanly on SIGTERM (no deadlock)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]

    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "server.py"), "--host", "127.0.0.1", "--port", str(free_port)],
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
    from indiecode.server import Run
    r = Run("run_ring_test", "p", ".")
    for i in range(600):
        r.emit({"type": "tick", "n": i})
    assert len(r.events) == 500
    assert r.events[0][0] == 101 and r.events[-1][0] == 600
    r.status = "done"

    REGISTRY._runs[r.id] = r
    server, port = _start_api_server()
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
    finally:
        REGISTRY._runs.pop(r.id, None)
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    tests = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_")]
    for name, t in tests:
        t()
        print(f"  {name} OK")
    print(f"\nALL {len(tests)} SERVER TESTS PASSED")
