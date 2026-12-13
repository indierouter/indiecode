"""Offline tests for recall, model routing, metrics, and tool-use evaluations."""
import json
import os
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
        with patch.object(providers, "chat", side_effect=[("", [tool], ""), ("3", None, "")]):
            self.assertTrue(evaluations.trial(providers.RuntimeState.from_ref("test"),
                                              evaluations.CASES["agents"][-1])["ok"])
        messages = [dict(role="tool", tool_call_id=str(i), content="x"*1000) for i in range(3)]
        self.assertEqual(workflows.deduplicate(messages), 2)
        self.assertEqual(messages[-1]["content"], "x"*1000)


if __name__ == "__main__":
    unittest.main()
