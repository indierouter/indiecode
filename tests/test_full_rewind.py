#!/usr/bin/env python3
"""Conversation and Git rewind regressions in an isolated repository."""

import io
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from indiecode import commands, core, permissions, sessions
from indiecode.state import STATE
from indiecode.tui.controller import TuiController


class FullRewindTest(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.home = Path(sandbox.name)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        env = patch.dict(os.environ, {"HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        state = patch.multiple(STATE, CWD=self.repo, HARNESS_HOME=self.home / ".indiecode",
                               SESSION_DIR=self.home / ".indiecode" / "sessions", TUI=None,
                               SYSTEM_PROMPT="system", JSON_MODE=False, MODE="edit",
                               PERMISSIONS={"mode": "edit"}, CHECKPOINTS_ENABLED=True)
        state.start()
        self.addCleanup(state.stop)
        self.git("init", "-q")
        self.tracked = self.repo / "tracked"
        self.tracked.write_text("initial")
        self.git("add", "tracked")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "initial")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True)

    def open_session(self, path=None):
        session = sessions.Session(path=path, messages=sessions.load_session(path) if path else None)
        self.addCleanup(session.close)
        return session

    def run_turn(self, session, prompt, content, *, compact=False):
        msg = {"role": "user", "content": prompt}
        session.messages.append(msg)
        session.append({"type": "message", "message": dict(msg)})

        def agent_loop(messages, *_args, before_mutate, **_kwargs):
            before_mutate()
            self.tracked.write_text(content)
            if compact:
                session.append({"type": "compaction", "summary": "turn summary", "kept": [msg]})
                messages[:] = [messages[0], {"role": "user", "content": "turn summary"}, msg]
            reply = {"role": "assistant", "content": f"reply to {prompt}"}
            messages.append(reply)
            session.append({"type": "message", "message": reply})
            return reply["content"]

        with patch.object(core, "agent_loop", side_effect=agent_loop), patch.object(core, "_log"):
            core.run_turn(session.messages, session)

    def test_rewind_numbered_turn_after_resume_and_keep_backup(self):
        session = self.open_session()
        self.run_turn(session, "première", "first")
        original_path = session.path
        session.close()

        session = self.open_session(original_path)
        self.run_turn(session, "second", "second", compact=True)
        self.tracked.write_text("staged")
        self.git("add", "tracked")
        self.tracked.write_text("working")
        later = self.repo / "later"
        later.write_text("untracked")
        journal = session.path.read_bytes()
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(commands.cmd_rewind("list", session).count("[--full]"), 2)

        output = []
        with patch.object(permissions, "confirm", return_value="yes") as confirm:
            commands.handle_command("/rewind --full 2", session, say=output.append)
        confirm.assert_called_once()
        self.assertIn("Rewound conversation", output[0])
        self.assertEqual(self.tracked.read_text(), "first")
        self.assertEqual(self.git("show", ":tracked"), "staged")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(later.read_text(), "untracked")
        self.assertEqual([m["content"] for m in session.messages[1:]], ["première", "reply to première"])
        self.assertEqual(sessions.load_session(original_path), session.messages)
        self.assertNotIn(b"turn summary", original_path.read_bytes())

        backup = next(path for path in sessions.list_sessions() if path != original_path)
        self.assertIn(backup.stem, output[0])
        self.assertEqual(backup.read_bytes(), journal)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(original_path.stat().st_mode), 0o600)
        self.assertEqual(sessions.load_session(backup)[-1]["content"], "reply to second")
        safety = sessions.ckpt_refs(original_path.stem, cwd=self.repo)[-1]
        self.assertEqual(self.git("show", f"{safety}:tracked"), "working")

        self.run_turn(session, "third", "third")
        with patch.object(permissions, "confirm", return_value="yes"):
            response = commands.cmd_rewind("--full", session)
        self.assertIn("Rewound conversation", response)
        self.assertEqual(self.tracked.read_text(), "first")
        self.assertEqual(sessions.load_session(original_path), session.messages)

    def test_tui_confirmation_and_transcript_replay(self):
        session = self.open_session()
        self.run_turn(session, "keep", "first")
        self.run_turn(session, "erase", "second")
        before = session.path.read_bytes()
        tui = TuiController(session)
        tui._replace_session(session)

        with patch.object(STATE, "TUI", tui), patch.object(sys.stdin, "isatty", return_value=True):
            for key in (("ctrl", "c"), ("char", "y")):
                tui._run_command("/rewind --full")
                self.assertTrue(tui.status["working"])
                event = tui.event_queue.get(timeout=3)
                self.assertEqual(event[0], "confirm")
                tui._process_event(event)
                self.assertEqual(session.path.read_bytes(), before)
                self.assertEqual(self.tracked.read_text(), "second")
                tui.handle_key(key)
                while tui.status["working"]:
                    tui._process_event(tui.event_queue.get(timeout=3))
                if key == ("ctrl", "c"):
                    self.assertEqual(tui.transcript[-1]["text"], "full rewind cancelled")
                    self.assertEqual(sessions.list_sessions(), [session.path])

        self.assertEqual([b["text"] for b in tui.transcript if b["type"] == "user"], ["keep"])
        self.assertEqual(self.tracked.read_text(), "first")
        self.assertIn("Rewound conversation", tui.transcript[-1]["text"])

    def test_missing_pair_and_failed_checkout_preserve_active_session(self):
        session = self.open_session()
        legacy = sessions.git_checkpoint(session.path.stem, 0, cwd=self.repo)
        session.append({"type": "checkpoint", "ref": legacy})
        self.run_turn(session, "prompt", "reply")
        journal = session.path.read_bytes()
        with patch.object(permissions, "confirm", return_value="yes") as confirm:
            self.assertIn("no rewindable conversation", commands.cmd_rewind("--full 1", session))
            confirm.assert_not_called()
            self.tracked.unlink()
            self.tracked.mkdir()
            self.assertIn("checkout is blocked", commands.cmd_rewind("--full 2", session))
        self.assertEqual(session.path.read_bytes(), journal)
        self.assertEqual(session.messages[-1]["content"], "reply to prompt")
        self.assertTrue(self.tracked.is_dir())

    def test_failed_journal_publication_rolls_back_working_tree(self):
        session = self.open_session()
        removed = self.repo / "removed.txt"
        removed.write_text("at checkpoint")
        self.run_turn(session, "prompt", "reply")
        removed.unlink()
        journal = session.path.read_bytes()
        replace = os.replace

        def fail_session_replace(source, destination):
            if destination == session.path:
                raise OSError("simulated publish failure")
            return replace(source, destination)

        with (patch.object(permissions, "confirm", return_value="yes"),
              patch.object(sessions.os, "replace", side_effect=fail_session_replace)):
            result = commands.cmd_rewind("--full", session)
        self.assertIn("simulated publish failure", result)
        self.assertIn("Restored the pre-rewind working tree", result)
        self.assertFalse(removed.exists())
        self.assertEqual(self.tracked.read_text(), "reply")
        self.assertEqual(session.path.read_bytes(), journal)
        self.assertEqual(session.messages[-1]["content"], "reply to prompt")

    def test_rewind_checks_safety_snapshot_covers_existing_files(self):
        session = self.open_session()
        preserved = self.repo / "preserved.txt"
        preserved.write_text("at checkpoint")
        self.run_turn(session, "prompt", "reply")
        (self.repo / ".gitignore").write_text("preserved.txt\n")
        preserved.write_text("currently ignored")
        with patch.object(permissions, "confirm", return_value="yes"):
            result = commands.cmd_rewind("--full", session)
        self.assertIn("safety checkpoint did not capture", result)
        self.assertEqual(preserved.read_text(), "currently ignored")
        self.assertEqual(session.messages[-1]["content"], "reply to prompt")

    def test_soft_and_hard_rewind_guard_gitignored_files_without_publish(self):
        preserved = self.repo / "preserved.txt"
        preserved.write_text("at checkpoint")
        ref = sessions.git_checkpoint("ignored-guard", 1, cwd=self.repo)
        self.assertIsNotNone(ref)
        (self.repo / ".gitignore").write_text("preserved.txt\n")
        preserved.write_text("currently ignored")
        for hard in (False, True):
            result = sessions.git_rewind(ref, cwd=self.repo, hard=hard)
            self.assertIn("safety checkpoint did not capture", result)
            self.assertEqual(preserved.read_text(), "currently ignored")

    def test_full_rewind_interrupt_after_journal_replace_restores_journal_and_fp(self):
        session = self.open_session()
        removed = self.repo / "removed.txt"
        removed.write_text("at checkpoint")
        self.run_turn(session, "prompt", "reply")
        removed.unlink()
        journal = session.path.read_bytes()
        replace = os.replace
        interrupted = False

        def interrupt_after_session_replace(source, destination):
            nonlocal interrupted
            result = replace(source, destination)
            if destination == session.path and not interrupted:
                interrupted = True
                raise KeyboardInterrupt()
            return result

        with (patch.object(permissions, "confirm", return_value="yes"),
              patch.object(sessions.os, "replace", side_effect=interrupt_after_session_replace)):
            result = commands.cmd_rewind("--full", session)
        self.assertTrue(interrupted)
        self.assertIn("Restored the pre-rewind working tree", result)
        self.assertFalse(removed.exists())
        self.assertEqual(self.tracked.read_text(), "reply")
        self.assertEqual(session.path.read_bytes(), journal)
        self.assertEqual(session.messages[-1]["content"], "reply to prompt")
        # self._fp must point at the live restored self.path, NOT an unlinked ghost inode
        session.append({"type": "note", "marker": "live-after-rollback"})
        self.assertIn(b"live-after-rollback", session.path.read_bytes())

    def test_rewind_at_ckpt_keep_cap_does_not_retire_target_ref(self):
        stem = "cap-test"
        created = []
        for i in range(sessions.CKPT_KEEP):
            self.tracked.write_text(f"state-{i}")
            ref = sessions.git_checkpoint(stem, i + 1, cwd=self.repo)
            self.assertIsNotNone(ref)
            created.append(ref)
        oldest = created[0]
        self.assertEqual(len(sessions.ckpt_refs(stem, cwd=self.repo)), sessions.CKPT_KEEP)
        self.tracked.write_text("dirty")
        result = sessions.git_rewind(oldest, cwd=self.repo)
        self.assertTrue(result.startswith("rewound working tree"), result)
        self.assertEqual(self.tracked.read_text(), "state-0")
        surviving = sessions.ckpt_refs(stem, cwd=self.repo)
        self.assertIn(oldest, surviving)
        self.assertEqual(len(surviving), sessions.CKPT_KEEP)

    def test_hard_rewind_skips_newly_added_submodule_gitlink(self):
        ref = sessions.git_checkpoint("submod-test", 1, cwd=self.repo)
        self.assertIsNotNone(ref)
        sub_src = self.home / "sub_src"
        sub_src.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=sub_src, check=True)
        (sub_src / "sub.txt").write_text("sub")
        subprocess.run(["git", "add", "sub.txt"], cwd=sub_src, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "sub init"], cwd=sub_src, check=True)
        subprocess.run(["git", "-c", "protocol.file.allow=always", "submodule", "-q", "add",
                        str(sub_src), "submod"], cwd=self.repo, check=True)
        extra = self.repo / "extra.txt"
        extra.write_text("delete me")
        self.tracked.write_text("changed")
        result = sessions.git_rewind(ref, cwd=self.repo, hard=True)
        self.assertTrue(result.startswith("rewound working tree"), result)
        self.assertIn("deleted 2 post-checkpoint file(s)", result)  # .gitmodules + extra.txt
        self.assertIn("submod", result)
        self.assertEqual(self.tracked.read_text(), "initial")
        self.assertFalse(extra.exists())
        self.assertTrue((self.repo / "submod").is_dir())
        self.assertEqual((self.repo / "submod" / "sub.txt").read_text(), "sub")


if __name__ == "__main__":
    with redirect_stdout(io.StringIO()):
        unittest.main()
