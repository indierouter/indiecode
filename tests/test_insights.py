"""Offline tests for recall, model routing, metrics, and tool-use evaluations."""
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fake_openai import FakeOpenAI

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from indiecode import evaluations, knowledge, providers, workflows, STATE


class Insights(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.cwd = Path(td.name)
        self.env = dict(os.environ, INDIECODE_HOME=str(self.cwd / "state"),
                        INDIECODE_MODEL="fake-model", INDIECODE_CONTEXT_TOKENS="8192")

    def ic(self, *args):
        run = subprocess.run([sys.executable, ROOT / "ic", *args, "--json"], env=self.env,
                             cwd=self.cwd, capture_output=True, timeout=12, text=True)
        self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
        return [json.loads(line) for line in run.stdout.splitlines()]

    def test_recall_scope_and_revision(self):
        self.ic("knowledge", "add", "deploy blue", "--kind", "decision", "--days", "1")
        self.ic("knowledge", "correct", "1", "deploy green")
        self.assertFalse(self.ic("knowledge", "list", "--cwd", str(self.cwd.parent)))
        note = self.ic("knowledge", "search", "deploy")[0]
        self.assertEqual((note["kind"], note["revision"], note["body"]), ("decision", 2, "deploy green"))
        with FakeOpenAI() as fake:
            self.env["INDIECODE_BASE_URL"] = fake.base_url
            self.ic("plan", "deploy")
            self.assertNotIn("deploy green", str(fake.requests[-1]))
            self.ic("plan", "--recall", "deploy")
            self.assertIn("deploy green", str(fake.requests[-1]))
        self.ic("knowledge", "forget", "1")
        self.assertFalse(self.ic("knowledge", "list"))

    def test_local_embeddings_and_expiry(self):
        with patch.dict(os.environ, INDIECODE_EMBEDDINGS_URL="http://example.invalid/fake"):
            with self.assertRaises(ValueError):
                knowledge._embedding("private")
        with patch.object(STATE, "HARNESS_HOME", self.cwd):
            with knowledge.store() as db:
                db.execute("""INSERT INTO notes(project, kind, body, embedding, vector, updated)
                           VALUES(?,?,?,?,?, ?)""", (str(STATE.CWD.resolve()), "note", "alice", "model", "[1,0]", 1))
            with patch.object(knowledge, "_embedding", return_value=("model", [1,0])):
                self.assertEqual(knowledge.search("bob")[0]["body"], "alice")
            with knowledge.store() as db:
                db.execute("UPDATE notes SET expires=1")
            self.assertEqual(knowledge.search(), [])

    def test_model_stats_compare(self):
        with FakeOpenAI() as fake:
            self.env["INDIECODE_BASE_URL"] = fake.base_url
            self.assertEqual(self.ic("models", "health")[0]["context_tokens"], 8192)
            rows = self.ic("models", "compare", "fake-model", "@env:second")
            self.assertEqual([r["correct"] for r in rows], [1, 1])
            self.assertEqual(sum(s["tokens"] for s in self.ic("models", "stats")), 30)

    def test_fallback_and_partial_stream(self):
        providers.load_providers()
        runtime = providers.RuntimeState.from_ref("primary")
        with patch.object(STATE, "FALLBACK_MODEL", "@env:secondary", create=True), \
                patch.object(providers, "_chat", side_effect=[ConnectionError(), ("ok", None, "")]) as chat:
            self.assertEqual(providers.chat([], runtime=runtime)[0], "ok")
            self.assertEqual(chat.call_args.args[-1].model_id, "secondary")
        class Broken:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def __iter__(self):
                yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n'
                raise ConnectionError("stream lost")
        with patch.object(STATE, "FALLBACK_MODEL", "@env:secondary", create=True), \
                patch.object(providers, "_post_cancellable", return_value=Broken()) as post:
            with self.assertRaises(ConnectionError):
                providers.chat([], runtime=runtime)
            self.assertEqual(post.call_count, 1)

    def test_eval_and_deduplicate(self):
        self.assertEqual(len(self.ic("eval", "regression", "--list")[0]), 8)
        tool = {"id": "1", "type": "function", "function": {"name": "inspect", "arguments": "{}"}}
        with patch.object(providers, "chat", side_effect=[("", [tool], ""), ("3", None, "")]) as mocked:
            self.assertTrue(evaluations.trial(providers.RuntimeState.from_ref("test"),
                                              evaluations.CASES["agents"][-1])["ok"])
            self.assertEqual(mocked.call_args_list[0].args[1], [evaluations.INSPECT])
            self.assertEqual(mocked.call_args_list[1].args[1], [evaluations.INSPECT])
        messages = [dict(role="tool", tool_call_id=str(i), content="x"*1000) for i in range(3)]
        self.assertEqual(workflows.deduplicate(messages), 2)
        self.assertEqual(messages[-1]["content"], "x"*1000)

    def test_eval_validates_args_budget_metrics_and_sanitizes_display(self):
        case = evaluations.CASES["agents"][-1]
        for bad_args in ("not-json", '{"extra": 1}', "[]", "", None):
            bad_tool = {"id": "1", "type": "function", "function": {"name": "inspect", "arguments": bad_args}}
            with patch.object(providers, "chat", return_value=("", [bad_tool], "")) as mocked:
                result = evaluations.trial(providers.RuntimeState.from_ref("test"), case)
            self.assertFalse(result["ok"], bad_args)
            self.assertEqual(mocked.call_count, 1)

        with patch.object(providers, "chat", side_effect=workflows.BudgetError("token limit reached")):
            with self.assertRaises(workflows.BudgetError):
                evaluations.trial(providers.RuntimeState.from_ref("test"), case)

        # Omitted usage reports tokens_per_success=None and cost_usd=None, and cli sets JSON_MODE.
        tool = {"id": "1", "type": "function", "function": {"name": "inspect", "arguments": "{}"}}
        answers = [c[3][0] for c in evaluations.CASES["coding"]]
        side_effect = []
        for ans in answers:
            side_effect.extend([("", [tool], ""), (ans, None, "")])
        out = io.StringIO()
        with (patch.object(STATE, "HARNESS_HOME", self.cwd / "state"),
              patch.object(STATE, "JSON_MODE", False),
              patch.object(STATE, "BUDGET", (None, None), create=True),
              patch.object(STATE, "BUDGET_FAILURE", "", create=True),
              patch.object(providers, "chat", side_effect=side_effect),
              redirect_stdout(out)):
            rc = evaluations.cli(["coding", "--json"])
            self.assertTrue(STATE.JSON_MODE)
        self.assertEqual(rc, 0)
        report = json.loads(out.getvalue())
        self.assertIsNone(report["tokens_per_success"])
        self.assertIsNone(report["cost_usd"])

        # Reported usage populates tokens_per_success and aggregate cost_usd.
        def fake_priced_chat(messages, _tools=None, *, runtime=None, **_kw):
            runtime.usage.add({"prompt_tokens": 1000, "completion_tokens": 1000, "total_tokens": 2000}, "gpt-4o")
            if len(messages) == 2:
                return "", [tool], ""
            for _, _, fixture, valid in evaluations.CASES["coding"]:
                if messages[-1]["content"] == fixture:
                    return valid[0], None, ""
            return "", None, ""

        out = io.StringIO()
        with (patch.object(STATE, "HARNESS_HOME", self.cwd / "state"),
              patch.object(STATE, "JSON_MODE", False),
              patch.object(STATE, "BUDGET", (None, None), create=True),
              patch.object(STATE, "BUDGET_FAILURE", "", create=True),
              patch.object(providers, "chat", side_effect=fake_priced_chat),
              redirect_stdout(out)):
            rc = evaluations.cli(["coding", "--model", "gpt-4o", "--json"])
        self.assertEqual(rc, 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report["tokens_per_success"], 4000.0)
        self.assertEqual(report["cost_usd"], 0.05)

        # Plain-text error details are sanitized against ANSI, bidi overrides, and newline spoofing.
        out = io.StringIO()
        with (patch.object(STATE, "HARNESS_HOME", self.cwd / "state"),
              patch.object(STATE, "JSON_MODE", True),
              patch.object(STATE, "BUDGET", (None, None), create=True),
              patch.object(STATE, "BUDGET_FAILURE", "", create=True),
              patch.object(providers, "chat", side_effect=RuntimeError("\x1b[31mboom\x1b[0m\u202e\nPASS forged")),
              redirect_stdout(out)):
            rc = evaluations.cli(["coding"])
            self.assertFalse(STATE.JSON_MODE)
        self.assertEqual(rc, 1)
        rendered = out.getvalue()
        self.assertNotIn("\x1b", rendered)
        self.assertNotIn("\u202e", rendered)
        self.assertNotIn("PASS forged", rendered)
        self.assertIn("boom", rendered)

        # End-to-end budget failure in `ic eval --json` emits JSON error and exits with code 7.
        with FakeOpenAI() as fake:
            env = dict(self.env, INDIECODE_BASE_URL=fake.base_url)
            run = subprocess.run([sys.executable, ROOT / "ic", "eval", "coding", "--max-tokens", "1", "--json"],
                                 env=env, cwd=self.cwd, capture_output=True, timeout=12, text=True)
            self.assertEqual(run.returncode, 7, run.stderr + run.stdout)
            err_lines = [json.loads(line) for line in run.stdout.splitlines()]
            self.assertEqual(len(err_lines), 1)
            self.assertEqual((err_lines[0]["type"], err_lines[0]["reason"]), ("error", "budget"))


if __name__ == "__main__":
    unittest.main()
