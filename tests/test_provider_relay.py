"""Docker defaults and the fixed-endpoint model relay. Real Docker is opt-in."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from indiecode import provider_relay, sandbox
from indiecode.sdk import Client
from indiecode.server import Run, RunRegistry, _sandbox_payload
from indiecode.state import STATE
from fake_openai import FakeOpenAI
from test_anthropic import provider_server
from test_sandbox import _policy
from test_server import _start_api_server, _stop_api_server


class RelayTests(unittest.TestCase):
    def test_default_requires_docker_explicit_process_works(self):
        with patch.dict(os.environ, {}, clear=True), patch("shutil.which", return_value=None):
            with self.assertRaisesRegex(sandbox.SandboxError, "Docker CLI"):
                sandbox.load_sandbox(ROOT, ROOT.parent, None)
            self.assertIsNone(sandbox.load_sandbox(ROOT, ROOT.parent, None, mode="process"))
            os.environ["INDIECODE_SERVER_SANDBOX"] = "process"
            self.assertIsNone(sandbox.load_sandbox(ROOT, ROOT.parent, None))
            with self.assertRaises(sandbox.SandboxError):
                sandbox.load_sandbox(ROOT, ROOT.parent, None, mode="docker")

    def test_default_checkpoint_and_disabled_checkpoint_flags(self):
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as tmp:
            policy = _policy(Path(tmp))
            for enabled in (True, False):
                worker = replace(policy, checkpoints=enabled).worker(str(policy.workspace), "edit", None, 5)
                try:
                    self.assertEqual("--no-checkpoint" in worker._create_command(), not enabled)
                finally:
                    worker.close()

    def test_relay_restricts_model_and_endpoint_and_keeps_host_key_private(self):
        for native in (False, True):
            with self.subTest(native=native), tempfile.TemporaryDirectory() as tmp, provider_server([
                (200, "application/json", {"data": []}), (200, "text/event-stream", b"data: stream\n\n"),
                (307, "text/plain", b"redirect"),
            ]) as (url, requests):
                policy = _policy(Path(tmp))
                worker = policy.worker(str(policy.workspace), "edit", None, 5)
                model = "fixture"
                key = "host-only-api-key"
                entry = dict(base_url=url, model=model, api_key=key, api="anthropic" if native else "openai")
                run = Run("test", "prompt", str(policy.workspace), sandbox=policy)
                with patch.multiple(STATE, PROVIDERS={"env": entry}, ACTIVE_PROVIDER="env",
                                    ACTIVE_MODEL_OVERRIDE=""):
                    data = _sandbox_payload(run, worker)
                self.assertNotIn(key, data)
                self.assertNotIn(url, data)
                path = worker.relay.path
                def request(method, route, body=None):
                    conn = provider_relay.WorkerConnection(3, str(path))
                    try:
                        conn.request(method, route, json.dumps(body) if body is not None else None,
                                     {"Authorization": "untrusted", "X-Api-Key": "untrusted",
                                      "X-Other": "untrusted"})
                        with conn.getresponse() as resp:
                            return resp.status, resp.read()
                    finally:
                        conn.close()
                try:
                    route = "/v1/messages" if native else "/v1/chat/completions"
                    self.assertEqual(request("GET", "/v1/other")[0], 404)
                    self.assertEqual(request("POST", route, {"model": "other"})[0], 400)
                    self.assertEqual(request("POST", "/bad", {"model": model})[0], 404)
                    self.assertTrue(requests.empty())
                    self.assertEqual(request("GET", "/v1/models")[0], 200)
                    self.assertEqual(request("POST", route, {"model": model}), (200, b"data: stream\n\n"))
                    self.assertEqual(request("GET", "/v1/models")[0], 502)
                    for target in ("/v1/models", route, "/v1/models"):
                        actual, headers, _ = requests.get_nowait()
                        self.assertEqual(actual, target)
                        self.assertNotIn("x-other", headers)
                        self.assertEqual(headers.get("x-api-key" if native else "authorization"),
                                         key if native else "Bearer " + key)
                finally:
                    worker.close()
                self.assertFalse(path.exists())

    def test_relay_forwards_retry_control_headers(self):
        with tempfile.TemporaryDirectory() as tmp, provider_server([
            (429, "application/json", {"error": "slow down"},
             {"Retry-After": "7", "x-should-retry": "true", "X-Internal-Secret": "do-not-leak"}),
            (500, "application/json", {"error": "fatal"},
             {"x-should-retry": "false"}),
        ]) as (url, _requests):
            policy = _policy(Path(tmp))
            worker = policy.worker(str(policy.workspace), "edit", None, 5)
            entry = dict(base_url=url, model="fixture", api_key="k", api="anthropic")
            run = Run("test", "prompt", str(policy.workspace), sandbox=policy)
            with patch.multiple(STATE, PROVIDERS={"env": entry}, ACTIVE_PROVIDER="env",
                                ACTIVE_MODEL_OVERRIDE=""):
                _sandbox_payload(run, worker)
            try:
                for expected_status, expected_ra, expected_retry in ((429, "7", "true"), (500, None, "false")):
                    conn = provider_relay.WorkerConnection(3, str(worker.relay.path))
                    try:
                        conn.request("POST", "/v1/messages", json.dumps({"model": "fixture"}))
                        with conn.getresponse() as resp:
                            resp.read()
                            self.assertEqual(resp.status, expected_status)
                            self.assertEqual(resp.getheader("Retry-After"), expected_ra)
                            self.assertEqual(resp.getheader("x-should-retry"), expected_retry)
                            self.assertIsNone(resp.getheader("X-Internal-Secret"))
                    finally:
                        conn.close()
            finally:
                worker.close()

    def test_relay_close_aborts_inflight_connection_without_cleanup_race(self):
        entered = threading.Event()
        release = threading.Event()

        def stalled_upstream(out):
            entered.set()
            release.wait(timeout=5)
            try:
                out.write(b'{"ok":true}')
            except OSError:
                pass

        with tempfile.TemporaryDirectory() as tmp, provider_server([
            (200, "application/json", stalled_upstream),
        ]) as (url, _requests):
            relay = provider_relay.ProviderRelay(
                {"base_url": url, "model": "fixture", "api_key": "k", "api": "openai"},
                timeout=10, uid=os.geteuid(),
            )
            relay_dir = Path(relay.directory.name)
            client_done = threading.Event()

            def client_request():
                conn = provider_relay.WorkerConnection(10, str(relay.path))
                try:
                    conn.request("POST", "/v1/chat/completions", json.dumps({"model": "fixture"}))
                    with conn.getresponse() as resp:
                        resp.read()
                except Exception:
                    pass
                finally:
                    conn.close()
                    client_done.set()

            thread = threading.Thread(target=client_request, daemon=True)
            thread.start()
            try:
                self.assertTrue(entered.wait(timeout=3))
                started = time.monotonic()
                relay.close()
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 2.0)
                self.assertFalse(relay.thread.is_alive())
                self.assertFalse(relay.path.exists())
                self.assertFalse(relay_dir.exists())
                self.assertTrue(client_done.wait(timeout=3))
            finally:
                release.set()
                relay.close()
                thread.join(timeout=2)


if os.environ.get("TEST_DOCKER_IMAGE"):
    class LiveRelayTests(unittest.TestCase):
        def test_worker_without_routes_reaches_localhost_provider(self):
            with tempfile.TemporaryDirectory() as tmp, FakeOpenAI() as provider:
                root = Path(tmp)
                workspace = root / "project"
                workspace.mkdir()
                with patch.dict(os.environ, {"INDIECODE_SERVER_SANDBOX_IMAGE": os.environ["TEST_DOCKER_IMAGE"],
                                             "INDIECODE_SERVER_SANDBOX_NETWORK": "none"}):
                    policy = sandbox.load_sandbox(workspace, root / "home", None, mode="docker")
                config = dict(base_url=provider.base_url, model="fake-model", api_key="host-only-key")
                with patch.multiple(STATE, PROVIDERS={"env": config}, ACTIVE_PROVIDER="env",
                                    ACTIVE_MODEL_OVERRIDE=""):
                    server, port = _start_api_server(workspace_root=workspace, registry=RunRegistry(sandbox=policy))
                    try:
                        with Client(f"http://127.0.0.1:{port}") as client:
                            result = client.run("What is 2+2?", sandbox={"mode": "docker"}, mode="plan")
                            self.assertEqual(result.status, "done", result.error)
                            self.assertEqual(result.text, "Four")
                            self.assertEqual(len(provider.requests), 1)
                    finally:
                        _stop_api_server(server)


if __name__ == "__main__":
    unittest.main()
