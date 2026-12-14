"""Offline team orchestration tests for workers, Git worktrees and operator controls."""
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from fake_openai import FakeOpenAI

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from indiecode import core, permissions, policy, team, team_git, team_worker
from indiecode.state import STATE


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
                try:
                    self._answer(payload, answer, tool_call=tool)
                except (BrokenPipeError, ConnectionResetError):
                    pass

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

    @unittest.skipUnless(os.name == "posix", "operator policy and audit")
    def test_policy_deny_absolute_path_audit_and_filter_output(self):
        self.home.chmod(0o700)
        policy_path = self.home / "policy.json"
        policy_path.write_text(json.dumps({
            "version": 1,
            "audit": True,
            "profiles": {
                "proj": {
                    "workspace": str(self.repo.resolve()),
                    "deny": [f"Write({self.repo.resolve() / 'secret.txt'})"],
                    "redact_env": ["TEAM_SECRET_VAL"],
                }
            },
        }))
        policy_path.chmod(0o600)
        self.env["TEAM_SECRET_VAL"] = "super-sensitive-team-val"

        def answer(messages):
            if messages[-1]["role"] == "tool":
                return "done super-sensitive-team-val password=inline-secret-val", None
            return call("write", path="secret.txt", content="denied\n")

        self.provider(answer)
        manifest = self.manifest({"id": "impl", "role": "implement"})
        result = self.team("--manifest", manifest)
        self.assertEqual(result["status"], "succeeded")
        attempt_result = result["tasks"]["impl"]["attempts"][0]["result"]
        self.assertNotIn("super-sensitive-team-val", attempt_result)
        self.assertNotIn("inline-secret-val", attempt_result)
        logs = self.cli("agents", "logs", result["id"], "--task", "impl")
        tool_result = next(e["event"] for e in logs if e["event"]["type"] == "tool_result")
        self.assertFalse(tool_result["ok"])
        self.assertIn("matches deny rule", tool_result["result"])
        self.assertNotIn("super-sensitive-team-val", json.dumps(logs))
        self.assertNotIn("inline-secret-val", json.dumps(logs))
        audit_report = self.cli("policy", "audit", "--cwd", str(self.repo))[0]
        self.assertGreaterEqual(audit_report["records"], 1)

        # Direct _install_policy checks: early denials are audited fail-closed and grants are not inherited.
        worktree = self.root / "wt"
        worktree.mkdir()
        (worktree / "allowed.txt").write_text("hi\n")
        policy_path.write_text(json.dumps({
            "version": 1,
            "audit": True,
            "profiles": {
                "proj": {
                    "workspace": str(self.repo.resolve()),
                    "require_grants": True,
                    "deny": [f"Write({self.repo.resolve() / 'secret.txt'})"],
                    "grants": [
                        {"tool": "write", "target": "allowed.txt", "expires_at": "2099-01-01T00:00:00Z"},
                    ],
                }
            },
        }))
        policy_path.chmod(0o600)
        orig_check = permissions.check_permission
        orig_danger = permissions.check_dangerous_path
        orig_build = core.build_capabilities
        try:
            with patch.multiple(STATE, HARNESS_HOME=self.home, CWD=worktree.resolve(),
                                MODE="edit", PERMISSIONS={}), \
                    patch.object(STATE, "POLICY_CWD", self.repo.resolve(), create=True), \
                    patch.dict(os.environ, {"INDIECODE_ENVIRONMENT": "development"}):
                team_worker._install_policy(worktree, self.repo)
                before = (self.home / "audit.jsonl").read_bytes().count(b"\n")
                self.assertEqual(permissions.check_permission("task", {})[0], "deny")
                self.assertEqual(permissions.check_permission("bash", {"command": "echo hi", "background": True})[0], "deny")
                self.assertEqual(permissions.check_permission("read", {"path": "../outside.txt"})[0], "deny")
                self.assertEqual(permissions.check_permission("read", {"path": ".git/config"})[0], "deny")
                self.assertEqual(permissions.check_permission("write", {"path": "secret.txt"})[0], "deny")
                after = (self.home / "audit.jsonl").read_bytes().count(b"\n")
                self.assertEqual(after - before, 5)
                # Source workspace grant must NOT be inherited in the isolated worktree.
                self.assertEqual(permissions.check_permission("write", {"path": "allowed.txt"})[0], "deny")
                # Tampered audit log fails closed on early denials too.
                audit_log = self.home / "audit.jsonl"
                audit_log.write_bytes(audit_log.read_bytes()[:-1])
                decision, reason = permissions.check_permission("read", {"path": ".git/config"})
                self.assertEqual(decision, "deny")
                self.assertIn("audit is unavailable", reason)
        finally:
            permissions.check_permission = orig_check
            permissions.check_dangerous_path = orig_danger
            core.build_capabilities = orig_build

    def test_worker_oversized_line_drain_stop_process_and_report_isolation(self):
        # Oversized line > _EVENT_BYTES is drained cleanly to '\n' without emitting broken fragments.
        log = self.root / "worker.jsonl"
        oversized = b"X" * (team._EVENT_BYTES + 4096) + b"\n"
        done_line = json.dumps({"type": "done", "result": "ok password=hidden_secret"}).encode("utf-8") + b"\n"
        report = {}
        with patch.multiple(STATE, HARNESS_HOME=self.home, CWD=self.repo):
            team._read_worker(io.BytesIO(oversized + done_line), log, report, threading.Lock(), self.repo)
        entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([e["type"] for e in entries], ["diagnostic", "done"])
        self.assertNotIn("hidden_secret", entries[1]["result"])
        self.assertEqual(report["result"], entries[1]["result"])

        # _stop_process handles PermissionError, ProcessLookupError, OSError and TimeoutExpired on both paths.
        proc = Mock(pid=999999)
        proc.wait.side_effect = [subprocess.TimeoutExpired("cmd", 2), subprocess.TimeoutExpired("cmd", 2)]
        with patch("os.killpg", side_effect=[PermissionError("nope"), ProcessLookupError("gone")]):
            team._stop_process(proc)
        self.assertEqual(proc.wait.call_count, 2)

        # _run_worker returns a snapshot isolated from a still-running daemon reader thread.
        initial_written = threading.Event()
        can_mutate = threading.Event()
        mutated = threading.Event()

        def lingering_reader(stream, _log, shared_report, lock, _source):
            stream.close()
            with lock:
                shared_report["result"] = "initial"
            initial_written.set()
            can_mutate.wait(timeout=3)
            with lock:
                shared_report["result"] = "mutated_after_return"
                shared_report["extra"] = "race"
            mutated.set()

        class FakeProc:
            returncode = 0
            stdout = io.BytesIO(b"")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def poll(self):
                return 0

        with patch.object(team, "_read_worker", side_effect=lingering_reader), \
                patch.object(team.subprocess, "Popen", return_value=FakeProc()), \
                patch.object(threading.Thread, "join", lambda self, timeout=None: initial_written.wait(timeout=3)), \
                patch.object(threading.Thread, "is_alive", lambda self: False), \
                patch.multiple(STATE, HARNESS_HOME=self.home):
            snap = team._run_worker(self.repo, {"source": str(self.repo)}, "plan",
                                    time.monotonic() + 10, threading.Event(), self.root / "snap.jsonl")
        can_mutate.set()
        self.assertTrue(mutated.wait(timeout=3))
        self.assertEqual(snap, {"result": "initial"})

    @unittest.skipUnless(os.name == "posix", "POSIX signal handling")
    def test_interrupt_pauses_cleanly_for_resume_with_zero_retries(self):
        reached = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        calls = []

        def answer(messages):
            calls.append(1)
            if len(calls) == 1:
                reached.set()
                release.wait(timeout=10)
                return "should not finish", None
            return "resumed cleanly", None

        self.provider(answer)
        manifest = self.manifest({"id": "step", "role": "plan"})
        with self.start("team", "team objective", "--manifest", manifest,
                        "--cwd", str(self.repo), "--retries", "0") as proc:
            self.assertTrue(reached.wait(timeout=8))
            run_id = json.loads(proc.stdout.readline())["id"]
            proc.send_signal(signal.SIGINT)
            rest, stderr = proc.communicate(timeout=10)
        release.set()
        self.assertEqual(proc.returncode, 130, (rest, stderr))
        paused = json.loads(rest)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["tasks"]["step"]["status"], "pending")
        self.assertEqual(paused["tasks"]["step"]["attempts"][0]["status"], "interrupted")
        self.assertEqual(paused["tasks"]["step"]["attempts"][0]["reason"], "interrupted")
        resumed = self.cli("agents", "resume", run_id)[-1]
        self.assertEqual(resumed["status"], "succeeded")
        self.assertEqual(len(resumed["tasks"]["step"]["attempts"]), 2)
        self.assertEqual(resumed["tasks"]["step"]["attempts"][1]["status"], "succeeded")

    def test_reassign_clears_provider_error_and_resume_reloads_manifest(self):
        self.provider(lambda _: ("reassigned ok", None))
        (self.home / "providers.json").write_text(json.dumps({
            "providers": {
                "broken_prov": {"base_url": "http://127.0.0.1:1/v1", "api_key": "k"},
            }
        }))
        manifest = self.manifest({"id": "step", "role": "plan", "provider": "broken_prov", "model": "old-model"})
        failed = self.team("--manifest", manifest, "--retries", "0", "--max-attempts", "3", code=1)
        self.assertEqual(failed["status"], "failed")
        run_dir = Path(failed["directory"])
        state_path = run_dir / "run.json"
        raw_state = json.loads(state_path.read_text(encoding="utf-8"))
        raw_state["error"] = "stale top-level error"
        state_path.write_text(json.dumps(raw_state), encoding="utf-8")

        # Load a TeamRun instance BEFORE reassign to verify run(resume=True) reloads self.tasks under lock.
        stale_run = team.TeamRun(run_dir, team._load_state(run_dir), json_output=False)
        self.assertEqual(stale_run.tasks["step"]["model"], "old-model")

        reassigned = self.cli("agents", "reassign", failed["id"], "--task", "step", "--model", "@env:fake-model")[0]
        self.assertEqual(reassigned["status"], "paused")
        self.assertNotIn("error", reassigned)
        updated_state = json.loads(state_path.read_text(encoding="utf-8"))
        task_entry = updated_state["manifest"]["tasks"][0]
        self.assertEqual(task_entry["model"], "@env:fake-model")
        self.assertNotIn("provider", task_entry)
        self.assertNotIn("error", updated_state)

        with patch.multiple(STATE, HARNESS_HOME=self.home, CWD=self.repo, MODE="edit", PERMISSIONS={}), \
                patch.dict(os.environ, self.env, clear=True):
            rc = stale_run.run(resume=True)
        self.assertEqual(rc, 0)
        self.assertEqual(stale_run.tasks["step"]["model"], "@env:fake-model")
        self.assertNotIn("provider", stale_run.tasks["step"])
        self.assertEqual(stale_run.state["status"], "succeeded")

    def test_remove_worktree_fallback_and_recover_cleans_leftovers(self):
        _, base = team_git.identify_repo(self.repo)
        run_dir = self.root / "fake-run"
        run_dir.mkdir()
        (run_dir / "worktrees").mkdir()
        git = team_git.TeamGit(run_dir, base)
        git.initialize(self.repo)

        # Half-created / unregistered directory in worktrees/ is removed cleanly via rmtree + prune fallback.
        broken = run_dir / "worktrees" / "broken-1"
        broken.mkdir()
        (broken / "partial.txt").write_text("partial\n")
        git.remove_worktree(broken)
        self.assertFalse(broken.exists())

        # _recover() cleans leftover worktrees from crashed controllers and marks running attempt interrupted.
        leftover = run_dir / "worktrees" / "crashed-1"
        leftover.mkdir()
        (leftover / "junk.txt").write_text("junk\n")
        state = {
            "schema": 1, "id": "0" * 32, "workspace": str(self.repo), "base": base,
            "mode": "edit", "status": "running", "seconds_used": 0.0, "settings": {},
            "manifest": {"tasks": [{"id": "a", "role": "plan"}]}, "prompt": "x",
            "limits": {"retries": 0, "max_attempts": 1, "jobs": 1, "timeout": 60,
                       "budget_seconds": 60, "max_rounds": 10},
            "tasks": {"a": {"status": "running", "attempts": [{"status": "running", "started": 1.0}]}},
        }
        run = team.TeamRun(run_dir, state)
        run._recover()
        self.assertFalse(leftover.exists())
        self.assertEqual(run.active_tasks["a"]["status"], "pending")
        self.assertEqual(run.active_tasks["a"]["attempts"][0]["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()
