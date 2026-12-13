"""Offline team orchestration tests for workers, Git worktrees and operator controls."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from fake_openai import FakeOpenAI

ROOT = Path(__file__).resolve().parents[1]


class TeamProvider(FakeOpenAI):
    def __init__(self, answer):
        self.answer = answer
        super().__init__()

    def _handler(self):
        parent = super()._handler()
        fake = self

        class Handler(parent):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append(payload)
                answer, tool = fake.answer(payload["messages"])
                self._answer(payload, answer, tool_call=tool)

        return Handler


def call(name, **args):
    return "", {"id": "call_test", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}


class TeamTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.home = self.root / "agent-home"
        self.home.mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("HARNESS_", "INDIECODE_")) and not k.endswith("_API_KEY")}
        self.env.update(INDIECODE_HOME=str(self.home), INDIECODE_MODEL="fake-model",
                        INDIECODE_CONTEXT_TOKENS="8192", INDIECODE_API_KEY="private-test-provider-key",
                        HOME=str(self.root), no_proxy="127.0.0.1,localhost")
        self.git("init", "-q")
        (self.repo / "source.txt").write_text("one\ntwo\nthree\n")
        self.git("add", ".")
        self.git("-c", "user.name=Team Test", "-c", "user.email=team@example.com", "commit", "-qm", "base")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env)

    def start(self, *args):
        return subprocess.Popen([sys.executable, "-m", "indiecode", *args, "--json"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                encoding="utf-8", cwd=ROOT, env=self.env)

    def cli(self, *args, code=0):
        with self.start(*args) as proc:
            stdout, stderr = proc.communicate(timeout=25)
        self.assertEqual(proc.returncode, code, (stdout, stderr))
        return [json.loads(line) for line in stdout.splitlines()]

    def manifest(self, *tasks):
        path = self.root / "team.json"
        path.write_text(json.dumps({"tasks": tasks}))
        return str(path)

    def team(self, *args, **kwargs):
        return self.cli("team", "Team objective", "--cwd", str(self.repo), *args, **kwargs)[-1]

    def provider(self, answer):
        fake = TeamProvider(answer).start()
        self.addCleanup(fake.close)
        self.env["INDIECODE_BASE_URL"] = fake.base_url
        return fake

    def test_token_budget_and_tool_ceiling(self):
        fake = self.provider(lambda _: ("done", None))
        manifest = self.manifest({"id": "reader", "role": "plan", "tools": ["read"], "max_tokens": 10})
        result = self.team("--manifest", manifest, code=1)
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertEqual(len(fake.requests), 1)
        self.assertEqual([s["function"]["name"] for s in fake.requests[0]["tools"]], ["read"])

    def test_default_run_handoffs_artifact_and_primary_checkout(self):
        def answer(messages):
            last = messages[-1]
            if last["role"] == "tool":
                return "implementation report", None
            text = last["content"]
            if "assigned changes" in text:
                return call("write", path="source.txt", content="one\nupdated\nthree\n")
            return ("review report" if "dependency changes" in text else "plan report"), None

        fake = self.provider(answer)
        tracked = self.repo / "source.txt"
        tracked.write_text("staged local work\n")
        self.git("add", "source.txt")
        tracked.write_text("unstaged local work\n")
        (self.repo / "untracked").write_text("private\n")
        def git_state():
            return self.git("status", "--porcelain=v1"), self.git("worktree", "list", "--porcelain"), self.git("show-ref")

        before = git_state()
        index = (self.repo / ".git" / "index").read_bytes()
        result = self.team("--verify", "grep -qx updated source.txt")
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(list(result["tasks"]), ["plan", "implement", "review", "verify"])
        patch = Path(result["patch"]).read_text()
        self.assertIn("-two\n+updated", patch)
        self.assertNotIn("local work", patch)
        self.assertEqual(tracked.read_text(), "unstaged local work\n")
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index)
        self.assertEqual(before, git_state())
        self.assertIn("plan report", fake.requests[1]["messages"][-1]["content"])
        review = fake.requests[3]
        self.assertIn("implementation report", review["messages"][-1]["content"])
        self.assertIn("+updated", review["messages"][-1]["content"])
        self.assertNotIn("write", {t["function"]["name"] for t in review["tools"]})
        self.assertEqual(self.cli("agents", "status", result["id"])[0]["patch"], result["patch"])
        logs = self.cli("agents", "logs", result["id"], "--task", "implement")
        self.assertIn("session", [e["event"]["type"] for e in logs])
        self.assertNotIn(self.env["INDIECODE_API_KEY"], json.dumps(logs))

    def test_dependency_order_and_patch_cumulative(self):
        def answer(messages):
            last = messages[-1]
            if last["role"] == "tool":
                return "done", None
            name = "first" if "First change" in last["content"] else "second"
            return call("write", path=f"{name}.txt", content=f"{name}\n")

        self.provider(answer)
        manifest = self.manifest({"id": "verify", "role": "verify", "depends_on": ["a", "b"],
                                  "command": "test -f first.txt && test -f second.txt"},
                                 {"id": "b", "role": "implement", "depends_on": ["a"], "prompt": "Second change"},
                                 {"id": "a", "role": "implement", "prompt": "First change"})
        result = self.team("--manifest", manifest)
        self.assertEqual(list(result["tasks"]), ["a", "b", "verify"])
        combined = Path(result["patch"]).read_text()
        self.assertIn("+first", combined)
        self.assertIn("+second", combined)
        second = Path(result["directory"], "patches", "b.patch").read_text()
        self.assertNotIn("first.txt", second)

    def test_parallel_conflict_blocks_join_and_preserves_patches(self):
        simultaneous = threading.Barrier(2)

        def answer(messages):
            last = messages[-1]
            if last["role"] == "tool":
                return "done", None
            simultaneous.wait(timeout=5)
            change = "left" if "Left change" in last["content"] else "right"
            return call("write", path="source.txt", content=f"one\n{change}\nthree\n")

        self.provider(answer)
        manifest = self.manifest({"id": "left", "role": "implement", "prompt": "Left change"},
                                 {"id": "right", "role": "implement", "prompt": "Right change"},
                                 {"id": "join", "role": "verify", "depends_on": ["left", "right"]},
                                 {"id": "after", "role": "review", "depends_on": ["join"]})
        result = self.team("--manifest", manifest, code=1)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["tasks"]["after"]["status"], "blocked")
        self.assertEqual(result["tasks"]["join"]["status"], "conflict")
        self.assertIn("right.patch", result["tasks"]["join"]["attempts"][0]["error"])
        self.assertEqual(sorted(p.name for p in Path(result["directory"], "patches").iterdir()),
                         ["left.patch", "right.patch"])
        self.assertNotIn("patch", result)

    def test_pause_and_resume_keep_completed_handoffs(self):
        reached = threading.Event()
        release = threading.Event()

        def answer(messages):
            if "propose a concrete" in messages[-1]["content"]:
                reached.set()
                release.wait(timeout=8)
                return "saved plan", None
            return "saved review", None

        fake = self.provider(answer)
        manifest = self.manifest({"id": "plan", "role": "plan"},
                                 {"id": "review", "role": "review", "depends_on": ["plan"]})
        with self.start("team", "team objective", "--manifest", manifest, "--cwd", str(self.repo)) as proc:
            try:
                self.assertTrue(reached.wait(timeout=8))
                run_id = json.loads(proc.stdout.readline())["id"]
                paused = self.cli("agents", "pause", run_id)[0]
                self.assertTrue(paused["pause_requested"])
            finally:
                release.set()
            rest, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, (rest, stderr))
        paused = json.loads(rest)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["tasks"]["plan"]["status"], "succeeded")
        self.assertEqual(paused["tasks"]["review"]["attempts"], [])
        self.assertEqual(self.cli("agents", "resume", run_id)[-1]["status"], "succeeded")
        self.assertEqual(len(fake.requests), 2)
        self.assertIn("saved plan", fake.requests[1]["messages"][-1]["content"])

    def test_timeout_retry_and_attempt_budget(self):
        def answer(messages):
            if len(fake.requests) == 1:
                return call("bash", command="sleep 20")
            return "finished retry", None

        fake = self.provider(answer)
        manifest = self.manifest({"id": "work", "role": "implement"})
        started = time.monotonic()
        result = self.team("--manifest", manifest, "--timeout", "1", "--retries", "1")
        self.assertLess(time.monotonic() - started, 7)
        self.assertEqual([a["status"] for a in result["tasks"]["work"]["attempts"]], ["failed", "succeeded"])
        self.assertEqual(result["tasks"]["work"]["attempts"][0]["reason"], "timeout")
        exhausted = self.team("--plan", "--manifest", self.manifest({"id": "a", "role": "plan"},
                                                                    {"id": "b", "role": "review", "depends_on": ["a"]}),
                              "--max-attempts", "1", code=1)
        self.assertEqual(exhausted["tasks"]["b"]["status"], "budget_exhausted")

    def test_plan_mode_and_shell_and_path_deny_rules(self):
        def answer(messages):
            if messages[-1]["role"] == "tool":
                return "result recorded", None
            if "assigned changes" in messages[-1]["content"]:
                return call("write", path="blocked.txt", content="denied\n")
            return "response", None

        fake = self.provider(answer)
        (self.home / "permissions.json").write_text(json.dumps(
            {"mode": "edit", "deny": [f"Write({self.repo / 'blocked.txt'})", "Bash(touch blocked*)"]}))
        self.assertEqual(list(self.team("--plan")["tasks"]), ["plan"])
        manifest = self.manifest({"id": "worker", "role": "implement"})
        error = self.team("--plan", "--manifest", manifest, code=3)
        self.assertIn("read-only", error["error"])
        result = self.team("--verify", "touch blocked-command", code=1)
        self.assertEqual(result["tasks"]["verify"]["attempts"][0]["reason"], "denied")
        logs = self.cli("agents", "logs", result["id"], "--task", "implement")
        tool_result = next(e["event"] for e in logs if e["event"]["type"] == "tool_result")
        self.assertFalse(tool_result["ok"])
        self.assertIn("matches deny rule", tool_result["result"])
        self.assertNotIn("bash", {t["function"]["name"] for t in fake.requests[0]["tools"]})

    def test_manifest_rejects_cycles_before_a_worker_starts(self):
        manifest = self.manifest({"id": "a", "role": "plan", "depends_on": ["b"]},
                                 {"id": "b", "role": "plan", "depends_on": ["a"]})
        error = self.team("--manifest", manifest, code=1)
        self.assertIn("dependency cycle", error["error"])
        self.assertFalse((self.home / "teams").exists())


if __name__ == "__main__":
    unittest.main()
