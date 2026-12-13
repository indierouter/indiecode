"""Durable job lifecycle through the public CLI and an offline provider."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from fake_openai import FakeOpenAI

ROOT = Path(__file__).resolve().parents[1]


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


if __name__ == "__main__":
    unittest.main()
