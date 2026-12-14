"""Durable job lifecycle through the public CLI and an offline provider."""
import argparse
import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from fake_openai import FakeOpenAI

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from indiecode import jobs, knowledge, models, operations, providers, workflows
from indiecode.state import STATE


class Jobs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "state"
        self.fake = FakeOpenAI().start()
        self.addCleanup(self.fake.close)
        self.env = dict(os.environ, INDIECODE_HOME=str(self.home), INDIECODE_BASE_URL=self.fake.base_url,
                        INDIECODE_MODEL="fake-model", INDIECODE_CONTEXT_TOKENS="8192")

    def ic(self, *args, code=0, program="ic"):
        run = subprocess.run([sys.executable, ROOT / program, *args, "--json"],
                             cwd=self.root, env=self.env, input="", capture_output=True,
                             text=True, timeout=15)
        self.assertEqual(run.returncode, code, (run.stdout, run.stderr))
        return [json.loads(line) for line in run.stdout.splitlines()]

    def test_detach_follow_artifacts_and_idempotency(self):
        args = ("run", "--background", "--plan", "--idempotency-key", "once")
        job = self.ic(*args, "2+2", program="harness.py")[0]
        self.assertNotIn("2+2", str(job))
        self.assertEqual(job["id"], self.ic(*args, "2+2")[0]["id"])
        self.ic(*args, "changed", code=1)
        events = self.ic("jobs", "follow", "1")
        self.assertEqual(events[-1]["status"], "done")
        self.assertEqual(events[-2]["result"], "Four")
        self.assertEqual(len(self.fake.requests), 1)
        files = self.ic("jobs", "artifacts", "1")
        self.assertEqual(len(files), 2)
        for f in files:
            self.assertEqual(Path(f["path"]).stat().st_mode & 0o777, 0o600)
        self.ic("jobs", "resume", "1", code=1)

    def test_queue_rejects_workspace_replacement(self):
        work = self.root / "work"
        work.mkdir()
        self.ic("run", "--cwd", work, "--background", "--enqueue-only", "2+2")
        work.rename(self.root / "prior")
        work.mkdir()
        self.ic("jobs", "work", "--once")
        row = self.ic("jobs")[0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("replaced", row["detail"])
        self.assertFalse(self.fake.requests)

    def test_worker_and_route(self):
        self.home.mkdir()
        (self.home / "models.json").write_text(json.dumps({"run": "small-model"}))
        self.ic("run", "--background", "--enqueue-only", "2+2")
        self.assertEqual(self.ic("jobs")[0]["status"], "queued")
        self.ic("jobs", "work", "--once")
        self.assertEqual(self.ic("jobs")[0]["status"], "done")
        self.assertEqual(self.fake.requests[-1]["model"], "small-model")

    def test_scheduled_cancel_resume_and_crash_recovery(self):
        self.ic("run", "--background", "--after", "50", "test")
        self.assertEqual(self.ic("jobs", "cancel", "1")[0]["status"], "cancelled")
        self.ic("jobs", "resume", "1")
        self.assertEqual(self.ic("jobs", "follow", "1")[-1]["status"], "done")
        db = sqlite3.connect(self.home / "jobs/queue.sqlite")
        with db:
            db.execute("UPDATE jobs SET status='running'")
        db.close()
        row = self.ic("jobs")[0]
        self.assertEqual(row["status"], "interrupted")
        self.ic("jobs", "resume", "1")
        again = self.ic("jobs", "follow", "1")[-1]
        self.assertEqual(again["session"], row["session"])
        self.assertEqual(again["attempt"], 2)

    def test_supervisor_crash_interrupts_agent_and_recovers_session(self):
        self.ic("run", "--background", "--enqueue-only", "sleep 30")
        with subprocess.Popen([sys.executable, ROOT / "ic", "jobs", "work", "--once"],
                              cwd=self.root, env=self.env) as supervisor:
            path = self.home / "jobs/1/1.jsonl"
            try:
                for _ in range(100):
                    if path.exists() and '"type": "tool_call"' in path.read_text():
                        break
                    time.sleep(0.05)
                else:
                    self.fail("agent never called the tool")
            finally:
                supervisor.kill()
        db = sqlite3.connect(self.home / "jobs/queue.sqlite")
        with db:
            db.execute("UPDATE jobs SET session=NULL")
        db.close()
        for _ in range(35):
            row = self.ic("jobs")[0]
            if row["status"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual(row["status"], "interrupted")
        self.assertTrue(row["session"])

    def test_timeout_and_invalid_combinations(self):
        self.ic("run", "--background", "--timeout", "1", "sleep 30")
        result = self.ic("jobs", "follow", "1", code=1)[-1]
        self.assertEqual(result["status"], "timed_out")
        for options in [("--api-key", "abc"), ("--yolo",), ("--retries", "1")]:
            self.ic("run", "--background", *options, "test", code=1)

    def test_budget_before_tools_and_bounded_repairs(self):
        self.assertEqual(self.ic("--max-tokens", "10", "run quick", code=7)[-1]["reason"], "budget")
        self.assertEqual(len(self.fake.requests), 1)
        self.ic("--max-cost-usd", "1", "test", code=7)
        self.assertEqual(len(self.fake.requests), 1)
        events = self.ic("run", "--verify", "test -f marker || { touch marker; echo broken; exit 1; }",
                         "--repair-attempts", "1", "test")
        self.assertEqual([e["ok"] for e in events if e["type"] == "verification"], [False, True])
        self.assertIn("broken", self.fake.requests[-1]["messages"][-1]["content"])

    def test_workflows_verified_turn_redacts_before_slicing_and_apply_profile_serve(self):
        # Secret spanning across the -4000 slice boundary must be redacted BEFORE slicing.
        secret_block = (
            "-----BEGIN PRIVATE KEY-----\n"
            + ("A" * 500) + "\n"
            + ("B" * 4500) + "\n"
            + "-----END PRIVATE KEY-----\n"
            + "tail-context"
        )
        attempts = []

        class DummySession:
            def __init__(self):
                self.messages = []
                self.events = []

            def append(self, item):
                self.events.append(item)

        def fake_turn(messages, session, verification=None):
            attempts.append(len(attempts))
            if len(attempts) == 1:
                raise operations.VerificationError(secret_block)
            return "repaired"

        session = DummySession()
        args = types.SimpleNamespace(verify="true", verify_timeout=10, repair_attempts=1)
        with patch.multiple(STATE, HARNESS_HOME=self.home, CWD=self.root, JSON_MODE=False):
            result = workflows.verified_turn(fake_turn, args, session)
        self.assertEqual(result, "repaired")
        repaired_msg = session.messages[0]["content"]
        self.assertIn("[redacted private key]", repaired_msg)
        self.assertNotIn("BBBBBBBB", repaired_msg)
        self.assertIn("tail-context", repaired_msg)

        # apply_profile must NOT set args.plan = True when args.serve is True under production/read_only.
        parser = argparse.ArgumentParser()
        with patch.multiple(STATE, HARNESS_HOME=self.home, CWD=self.root, MODE="edit",
                            PERMISSIONS={}, NO_EXTENSIONS=False), \
                patch.dict(os.environ, {"INDIECODE_ENVIRONMENT": "production"}):
            serve_args = types.SimpleNamespace(serve=True, plan=False, yolo=False, verify=None, trust=True)
            workflows.apply_profile(serve_args, parser)
            self.assertFalse(serve_args.plan)
            self.assertFalse(serve_args.trust)
            self.assertEqual(STATE.MODE, "plan")

            normal_args = types.SimpleNamespace(serve=False, plan=False, yolo=False, verify=None, trust=True)
            workflows.apply_profile(normal_args, parser)
            self.assertTrue(normal_args.plan)

    @unittest.skipUnless(os.name == "posix", "POSIX SIGTERM and flock")
    def test_sigterm_graceful_shutdown_writes_trace_and_updates_sqlite(self):
        self.ic("run", "--background", "--enqueue-only", "sleep 30")
        with subprocess.Popen([sys.executable, ROOT / "ic", "jobs", "work", "--once"],
                              cwd=self.root, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as supervisor:
            path = self.home / "jobs/1/1.jsonl"
            try:
                for _ in range(100):
                    if path.exists() and '"type": "tool_call"' in path.read_text():
                        break
                    time.sleep(0.05)
                else:
                    self.fail("agent never called the tool")
                supervisor.terminate()  # SIGTERM
                supervisor.wait(timeout=8)
            finally:
                if supervisor.poll() is None:
                    supervisor.kill()
        trace_path = self.home / "jobs/1/1.otlp.json"
        self.assertTrue(trace_path.is_file(), "SIGTERM should still write OTLP trace")
        trace = json.loads(trace_path.read_text())
        attrs = {a["key"]: a["value"]["stringValue"]
                 for a in trace["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]}
        self.assertEqual(attrs["job.status"], "interrupted")
        lock_path = self.home / "jobs/1.lock"
        self.assertEqual(lock_path.stat().st_mode & 0o777, 0o600)
        with contextlib.closing(sqlite3.connect(self.home / "jobs/queue.sqlite")) as db:
            mode = db.execute("PRAGMA journal_mode").fetchone()[0]
            status = db.execute("SELECT status FROM jobs WHERE id=1").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        self.assertEqual(status, "interrupted")

    @unittest.skipUnless(os.name == "posix", "POSIX flock")
    def test_work_skips_locked_job_and_does_not_starve_on_retry_backoff(self):
        import fcntl

        self.ic("run", "--background", "--enqueue-only", "--plan", "2+2")
        self.ic("run", "--background", "--enqueue-only", "--plan", "2+2")
        lock_path = self.home / "jobs/1.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        # Hold exclusive lease on job 1 so work --once must skip it and run job 2.
        with lock_path.open("a+b") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.ic("jobs", "work", "--once")
        rows = {r["id"]: r for r in self.ic("jobs")}
        self.assertEqual(rows[1]["status"], "queued")
        self.assertEqual(rows[2]["status"], "done")

        # Retry backoff in work mode must not block other due jobs.
        # Use a fast-failing non-retryable HTTP 400 endpoint so attempt 1 fails immediately with exit code 1.
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading

        class Fail400(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                body = b'{"error":{"message":"bad request","type":"invalid_request_error"}}'
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        fail_srv = HTTPServer(("127.0.0.1", 0), Fail400)
        threading.Thread(target=fail_srv.serve_forever, daemon=True).start()
        self.addCleanup(fail_srv.server_close)
        self.addCleanup(fail_srv.shutdown)
        fail_url = f"http://127.0.0.1:{fail_srv.server_port}/v1"

        self.ic("run", "--background", "--enqueue-only", "--plan", "--retries", "2", "--base-url", fail_url, "2+2")
        self.ic("run", "--background", "--enqueue-only", "--plan", "2+2")
        # Job 1 is already queued (earlier), cancel it so job 3 (failing with retries) is first due, then job 4 (healthy).
        self.ic("jobs", "cancel", "1")
        started = time.monotonic()
        self.ic("jobs", "work", "--once")  # runs attempt 1 of job 3, schedules 2s backoff, returns immediately
        self.ic("jobs", "work", "--once")  # immediately runs job 4 without sleeping for job 3's backoff
        elapsed = time.monotonic() - started
        rows = {r["id"]: r for r in self.ic("jobs")}
        self.assertEqual(rows[3]["status"], "queued")
        self.assertEqual(rows[3]["attempt"], 1)
        self.assertGreater(rows[3]["available"], rows[3]["updated"])
        self.assertEqual(rows[4]["status"], "done")
        self.assertLess(elapsed, 2.0)

    def test_attempt_json_validation_prod_env_follow_drain_and_show_sanitize(self):
        # _child_environment never downgrades prod/production back to weaker submit-time environment.
        with patch.dict(os.environ, {"INDIECODE_ENVIRONMENT": "production"}):
            self.assertEqual(jobs._child_environment({"environment": "development"}), "production")
        with patch.dict(os.environ, {"INDIECODE_ENVIRONMENT": "PROD"}):
            self.assertEqual(jobs._child_environment({"environment": "staging"}), "production")
        with patch.dict(os.environ, {"INDIECODE_ENVIRONMENT": "development"}):
            self.assertEqual(jobs._child_environment({"environment": "staging"}), "staging")

        # Non-dict / incomplete JSON lines in worker stdout never crash _attempt().
        with patch.multiple(STATE, HARNESS_HOME=self.home, CWD=self.root):
            with jobs.database() as db:
                info = self.root.stat()
                spec = {
                    "environment": "development", "workspace": [info.st_dev, info.st_ino],
                    "flags": [], "prompt": "hi", "timeout": 10, "idle": None, "retries": 0, "delay": 0,
                }
                now = time.time()
                cur = db.execute(
                    "INSERT INTO jobs(status,cwd,attempt,created,available,updated,spec) VALUES('running',?,1,?,?,?,?)",
                    (str(self.root.resolve()), now, now, now, json.dumps(spec)),
                )
                job_id = cur.lastrowid
                row = jobs._get(db, job_id)

                def fake_popen(_cmd, stdout=None, **_kwargs):
                    stdout.write(b'[1, 2, 3]\n"plain"\n{"type": "session"}\n'
                                 b'{"type": "session", "session_id": 123}\n'
                                 b'{"type": "session", "session_id": "sess-ok"}\n'
                                 b'{"type": "error", "reason": ["bad"]}\n')
                    stdout.flush()

                    class DoneProc:
                        pid = os.getpid()
                        returncode = 0

                        def poll(self):
                            return 0

                    return DoneProc()

                with jobs._lease(job_id) as lock, patch.object(jobs.subprocess, "Popen", side_effect=fake_popen):
                    status, rc, detail = jobs._attempt(db, row, spec, lock)
                self.assertEqual((status, rc, detail), ("done", 0, None))
                self.assertEqual(jobs._get(db, job_id)["session"], "sess-ok")

                # _follow() drains remaining unread lines from attempt 1 before switching to attempt 2.
                job_dir = jobs._root() / str(job_id)
                (job_dir / "1.jsonl").write_bytes(b'{"a":1}\n{"a":2}\n')
                (job_dir / "2.jsonl").write_bytes(b'{"b":1}\n')
                snapshots = [
                    {"id": job_id, "status": "running", "cwd": str(self.root), "attempt": 1,
                     "created": now, "available": now, "updated": now, "session": None, "exit_code": None, "detail": None},
                    {"id": job_id, "status": "done", "cwd": str(self.root), "attempt": 2,
                     "created": now, "available": now, "updated": now, "session": None, "exit_code": 0, "detail": None},
                ]
                call_idx = {"n": 0}

                def fake_get(_db, _job):
                    idx = min(call_idx["n"], len(snapshots) - 1)
                    call_idx["n"] += 1
                    return snapshots[idx]

                # Simulate attempt 1 initially having only line 1, then line 2 written before attempt 2 starts.
                (job_dir / "1.jsonl").write_bytes(b'{"a":1}\n')

                def fake_sleep(_):
                    (job_dir / "1.jsonl").write_bytes(b'{"a":1}\n{"a":2}\n')

                buf = io.BytesIO()
                fake_stdout = types.SimpleNamespace(buffer=buf, write=lambda s: None, flush=lambda: None)
                with patch.object(jobs, "_get", side_effect=fake_get), \
                        patch.object(jobs, "_recover"), \
                        patch.object(jobs.time, "sleep", side_effect=fake_sleep), \
                        patch.object(jobs, "_show"), \
                        patch.object(sys, "stdout", fake_stdout):
                    rc = jobs._follow(db, job_id)
                self.assertEqual(rc, 0)
                self.assertEqual(buf.getvalue(), b'{"a":1}\n{"a":2}\n{"b":1}\n')

            # _show() plain-text output strips ANSI escapes and control/bidi chars.
            out = io.StringIO()
            dirty_row = {"id": 7, "status": "failed", "attempt": 1,
                         "cwd": "/tmp/\x1b[31mevil\x1b[0m", "detail": "bad\u202e\nspoof"}
            with patch.object(STATE, "JSON_MODE", False), contextlib.redirect_stdout(out):
                jobs._show(dirty_row)
            rendered = out.getvalue()
            self.assertNotIn("\x1b", rendered)
            self.assertNotIn("\u202e", rendered)
            self.assertEqual(len(rendered.splitlines()), 1)

            # _lease() rejects symlinks via O_NOFOLLOW.
            if os.name == "posix":
                target = self.root / "real.txt"
                target.write_text("x")
                sym = jobs._root() / "999.lock"
                sym.symlink_to(target)
                with self.assertRaises(OSError):
                    with jobs._lease(999):
                        pass

    def test_knowledge_fallbacks_policy_filtering_clock_skew_multimodal_and_expired_dup(self):
        self.home.mkdir(mode=0o700, exist_ok=True)
        policy_path = self.home / "policy.json"
        policy_path.write_text(json.dumps({
            "version": 1,
            "profiles": {"p": {"workspace": str(self.root.resolve()), "redact_env": ["KB_SECRET_ENV"]}},
        }))
        policy_path.chmod(0o600)

        with patch.multiple(STATE, HARNESS_HOME=self.home, CWD=self.root.resolve(),
                            WORKER_MODE=False, JSON_MODE=False), \
                patch.object(STATE, "RECALL", True, create=True), \
                patch.dict(os.environ, {"KB_SECRET_ENV": "top-secret-kb-val"}):
            # add filters via policy.filter_output (redact_env + password=) and sets STATE.JSON_MODE.
            with contextlib.redirect_stdout(io.StringIO()):
                knowledge.cli(["add", "deploy", "top-secret-kb-val", "password=my_pw", "--json"])
            self.assertTrue(STATE.JSON_MODE)
            notes = knowledge.search("deploy")
            self.assertEqual(len(notes), 1)
            self.assertNotIn("top-secret-kb-val", notes[0]["body"])
            self.assertNotIn("my_pw", notes[0]["body"])

            # WAL mode enabled on store().
            with knowledge.store() as db:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                # Insert a future-timestamp note to verify clock-skew does not trigger ZeroDivisionError.
                db.execute("UPDATE notes SET updated=? WHERE id=1", (time.time() + 86400,))
            self.assertEqual(len(knowledge.search("deploy")), 1)

            # Multimodal user messages and embedding server failure fallback to lexical search in recall().
            messages = [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
                {"type": "text", "text": "how do we deploy?"},
            ]}]
            for exc in (OSError("down"), http.client.RemoteDisconnected("closed"), ValueError("bad"), KeyError("data"), TypeError("bad")):
                with patch.object(knowledge, "_embedding", side_effect=exc):
                    recalled = knowledge.recall(messages)
                self.assertIn("deploy", recalled)
                self.assertNotIn("top-secret-kb-val", recalled)

            # SQLite store() errors in recall() return "" instead of crashing turns.
            with patch.object(knowledge, "store", side_effect=sqlite3.OperationalError("locked")):
                self.assertEqual(knowledge.recall(messages), "")

            # Live duplicate raises clean ValueError; expired duplicate is deleted before INSERT/UPDATE.
            with self.assertRaisesRegex(ValueError, "note already exists"):
                with contextlib.redirect_stdout(io.StringIO()):
                    knowledge.cli(["add", notes[0]["body"]])
            with knowledge.store() as db:
                db.execute("UPDATE notes SET expires=? WHERE id=1", (time.time() - 10,))
            with contextlib.redirect_stdout(io.StringIO()):
                knowledge.cli(["add", notes[0]["body"]])
            self.assertEqual(len(knowledge.search("deploy")), 1)

    def test_models_validate_base_url_override_default_provider_wal_and_sanitize(self):
        self.home.mkdir(mode=0o700, exist_ok=True)
        # Reject file://, embedded credentials, query, and fragment in --base-url.
        for bad_url in (
            "file:///etc/passwd",
            "http://user:pass@127.0.0.1:8080/v1",
            "http://127.0.0.1:8080/v1?x=1",
            "http://127.0.0.1:8080/v1#frag",
        ):
            args = types.SimpleNamespace(base_url=bad_url, provider=None, model=None)
            with self.assertRaises(ValueError):
                models.configure(args)

        # --base-url must actually override the endpoint even when a default provider exists in providers.json.
        (self.home / "providers.json").write_text(json.dumps({
            "providers": {
                "other": {"base_url": "http://127.0.0.1:1/v1", "default": True, "api_key": "other-key"},
            }
        }))
        out = self.ic("models", "health", "--base-url", self.fake.base_url, "-m", "fake-model")
        self.assertTrue(out[0]["ok"])
        self.assertEqual(out[0]["context_tokens"], 8192)

        # metrics() enables WAL mode and cli() sets STATE.JSON_MODE and sanitizes plain-text output.
        with patch.multiple(STATE, HARNESS_HOME=self.home, JSON_MODE=False):
            with models.metrics() as db:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            out_buf = io.StringIO()
            with patch.object(models, "configure"), \
                    patch.object(models, "measure", return_value={"ok": False, "error": "\x1b[31mbad\u202e\nline"}), \
                    contextlib.redirect_stdout(out_buf):
                rc = models.cli(["health"])
            self.assertEqual(rc, 1)
            self.assertFalse(STATE.JSON_MODE)
            text = out_buf.getvalue()
            self.assertNotIn("\x1b", text)
            self.assertNotIn("\u202e", text)
            self.assertEqual(len(text.splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
