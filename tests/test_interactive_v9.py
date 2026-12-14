"""Session branches, interactive panels and operator shell permission checks."""
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from indiecode import commands, core, sessions
from indiecode.state import STATE
from indiecode.tui.controller import TuiController


class InteractiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.work = self.home / "work"
        self.work.mkdir()
        self.state = self.home / "state"
        overrides = patch.multiple(STATE, HARNESS_HOME=self.state, SESSION_DIR=self.state / "sessions",
                                   SPOOL_DIR=self.state / "spool", CWD=self.work, SYSTEM_PROMPT="instructions",
                                   MODE="edit", PERMISSIONS={"mode": "edit", "allow": [], "deny": []},
                                   CONFIG_ERRORS=[], JSON_MODE=False, TUI=None)
        overrides.start()
        self.addCleanup(overrides.stop)
        env = patch.dict(os.environ, {"HOME": str(self.home), "INDIECODE_ENVIRONMENT": "development"})
        env.start()
        self.addCleanup(env.stop)
        self.session = sessions.Session()
        self.addCleanup(self.session.close)
        self.tui = TuiController(self.session)
        self.addCleanup(lambda: self.tui.session.close())

    def key_text(self, value):
        for char in value:
            self.tui.handle_key(("char", char))

    def test_branches_journal_and_switches_back(self):
        parent = self.session.path
        for role, content in [("user", "first question"), ("assistant", "first answer")]:
            message = {"role": role, "content": content}
            self.session.messages.append(message)
            self.session.append({"type": "message", "message": message})
        before = parent.read_bytes()
        self.tui._run_command("/branch")
        branch = self.tui.session
        self.assertNotEqual(branch.path, parent)
        self.assertEqual(parent.read_bytes(), before)
        self.assertEqual(branch.messages, self.session.messages)
        self.assertEqual(branch.usage.snapshot()["requests"], 0)
        self.assertEqual([row for row in map(json.loads, branch.path.read_text().splitlines()) if row["type"] == "branch"],
                         [{"type": "branch", "parent_session": parent.stem}])
        self.tui._run_command(f"/sessions pick {parent.stem}")
        self.tui.handle_key(("enter",))
        self.assertEqual(self.tui.session.path, parent)
        self.assertEqual(self.tui.transcript[1]["text"], "first answer")

    def test_panels_recall_and_attach_without_sending(self):
        self.tui._record_history("previous design question")
        self.tui._record_history("other history")
        self.tui._record_history("/shell secret-argument")
        self.assertNotIn("secret-argument", (self.state / "history").read_text())
        self.tui.handle_key(("ctrl", "r"))
        self.key_text("design")
        self.tui.handle_key(("enter",))
        self.assertEqual(self.tui.input_buffer, "previous design question")
        self.assertIsNone(self.tui.pending_message)
        (self.work / "file with spaces.py").write_text("answer = 5\n")
        self.tui.handle_key(("ctrl", "f"))
        self.key_text("spaces")
        self.tui.handle_key(("enter",))
        self.assertIn('@"file with spaces.py"', self.tui.input_buffer)
        self.assertIn("answer = 5", core.expand_file_references(self.tui.input_buffer, self.work))
        self.tui.handle_key(("ctrl", "k"))
        self.key_text("shell")
        self.tui.handle_key(("enter",))
        self.assertEqual(self.tui.input_buffer, "/shell ")
        self.assertIsNone(self.tui.pending_message)

    def test_status_reads_current_workspace_jobs_and_context(self):
        jobs = self.state / "jobs"
        jobs.mkdir()
        with contextlib.closing(sqlite3.connect(jobs / "queue.sqlite")) as db:
            db.execute("CREATE TABLE jobs (id INTEGER, status TEXT, attempt INTEGER, cwd TEXT)")
            db.executemany("INSERT INTO jobs VALUES(?,?,?,?)",
                           [(7, "running", 2, str(self.work)), (8, "queued", 0, str(self.home))])
            db.commit()
        self.tui.handle_key(("ctrl", "t"))
        self.assertIn("Context ~", "\n".join(row[0] for row in self.tui.panel.rows))
        self.key_text("running")
        self.assertEqual(self.tui.panel.matches(), [("  #7  running  ·  attempt 2", "", None)])
        self.tui.handle_key(("escape",))
        self.assertIsNone(self.tui.panel)

    def test_shell_uses_existing_permissions_and_can_abort(self):
        def run(command):
            self.tui._run_command(f"/shell {command}")
            pending, self.tui.pending_message = self.tui.pending_message, None
            return self.tui.spawn_worker(pending)

        with patch.object(STATE, "TUI", self.tui):
            STATE.PERMISSIONS["mode"] = "plan"
            thread = run("touch unapproved")
            thread.join(timeout=3)
            self.tui.drain_events()
            self.assertFalse(thread.is_alive())
            self.assertFalse((self.work / "unapproved").exists())
            tool = next(block for block in self.tui.transcript if block["type"] == "tool")
            self.assertIn("read-only", tool["result"])
            STATE.PERMISSIONS["mode"] = "edit"
            thread = run("printf shell-started; sleep 20")
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                self.tui.drain_events()
                if any("shell-started" in block.get("stream", "") for block in self.tui.transcript):
                    break
                time.sleep(0.01)
            self.tui.handle_key(("ctrl", "c"))
            thread.join(timeout=3)
            self.tui.drain_events()
            self.assertFalse(thread.is_alive())
            self.assertFalse(self.tui.status["working"])
            self.assertTrue(any("abort" in block.get("result", "").lower() for block in self.tui.transcript))
            self.assertEqual(len(self.session.messages), 1)

    def test_session_tabs_preserve_drafts_and_shortcuts(self):
        (self.state / "shortcuts.json").write_text('{"alt-j":"status","alt-p":"status","alt-n":"files"}')
        self.tui = TuiController(self.session)
        self.assertIn(("alt", b"j"), self.tui.shortcuts)
        self.assertNotIn(("alt", b"p"), self.tui.shortcuts)
        self.assertNotIn(("alt", b"n"), self.tui.shortcuts)
        self.tui._record_history("hist one")
        self.tui.handle_key(("alt", b"p"))
        self.assertIsNone(self.tui.panel)
        self.assertEqual(self.tui.input_buffer, "hist one")
        self.tui.handle_key(("alt", b"n"))
        self.assertIsNone(self.tui.panel)
        self.assertEqual(self.tui.input_buffer, "")
        self.tui.handle_key(("alt", b"j"))
        self.assertEqual(self.tui.panel.kind, "status")
        self.tui.handle_key(("escape",))
        self.tui._run_command("/branch")
        self.key_text("draft")
        self.tui.handle_key(("alt", b"1"))
        self.assertEqual(self.tui.input_buffer, "")
        self.tui.handle_key(("alt", b"2"))
        self.assertEqual(self.tui.input_buffer, "draft")

    def test_files_panel_ctrl_r_refreshes_immediately_within_cache_ttl(self):
        (self.work / "initial.py").write_text("x = 1\n")
        self.tui.handle_key(("ctrl", "f"))
        self.assertEqual(self.tui.panel.kind, "files")
        self.assertEqual([r[0] for r in self.tui.panel.rows], ["initial.py"])
        (self.work / "newly_added.py").write_text("y = 2\n")
        # Default cached lookup still returns stale list within 10s TTL
        self.assertNotIn("newly_added.py", [p for p, _ in commands._cached_repo_files(False)])
        # Pressing Ctrl-R inside the Files panel passes force=True and shows the new file immediately
        self.tui.handle_key(("ctrl", "r"))
        self.assertIn("newly_added.py", [r[0] for r in self.tui.panel.rows])

    def test_production_commands_and_wide_diff(self):
        with patch.dict(os.environ, INDIECODE_ENVIRONMENT="production"):
            self.assertIn("ERROR", commands.cmd_init())
            self.assertIn("ERROR", commands.cmd_rewind("1", self.session))
            STATE.MODE = STATE.PERMISSIONS["mode"] = "plan"
            self.tui.handle_key(("shift_tab",))
            self.tui._run_command("/mode edit")
            self.assertEqual(STATE.MODE, "plan")
            self.tui._run_command("/trust")
            self.assertTrue(self.tui.transcript[-1]["text"].startswith("ERROR:"))
            self.tui._run_command("/trust ttl 3")
            self.assertTrue(self.tui.transcript[-1]["text"].startswith("ERROR:"))
        self.tui.expand_tools = True
        lines = self.tui._render_tool_diff_lines("@@ -1 +1 @@\n-old\n+new", 120, 20)
        row = "".join(text for text, _ in lines[-1])
        self.assertTrue("-old" in row and "│" in row and "+new" in row)

    def test_low_bandwidth_coalesces_worker_redraws(self):
        class Term:
            def size(self):
                return 85, 20

        self.tui._run_command("/bandwidth low")
        self.tui.status["working"] = True
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.tui.render(Term())
            previous = output.getvalue()
            self.tui._info("coalesced render")
            self.tui.render(Term())
            self.assertEqual(output.getvalue(), previous)
            self.tui.handle_key(("char", "z"))
            self.tui.render(Term())
            frame_text = "\n".join("".join(char for char, _ in row) for row in self.tui._frame.cells)
            self.assertIn("coalesced render", frame_text)


if __name__ == "__main__":
    unittest.main()
