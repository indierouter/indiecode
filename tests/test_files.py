#!/usr/bin/env python3
"""File, session, and subprocess regressions. Run with python3 tests/test_files.py."""

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from indiecode import sessions
from indiecode.execution_context import _TOOL_CONTEXT
from indiecode.state import STATE
from indiecode.tools import file_ops
from indiecode.tools.common import ToolResult, write_private_json


class FilesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        config = patch.multiple(
            STATE, CWD=self.root, SPOOL_DIR=self.root / "state" / "spool",
            SESSION_DIR=self.root / "state" / "sessions", CHECKPOINTS_ENABLED=True,
            BASH_INHERIT_API_KEYS=False)
        config.start()
        self.addCleanup(config.stop)

    def test_invalid_write_and_failed_replace_preserve_file(self):
        path = self.root / "source"
        path.write_bytes(b"original\r\n")
        self.assertIn("ERROR:", file_ops.tool_write("source", "\ud800"))
        self.assertIn("ERROR:", file_ops.tool_write("source", None))
        with patch.object(file_ops.os, "replace", side_effect=OSError("simulated failure")):
            self.assertIn("simulated failure", file_ops.tool_write("source", "new"))
        self.assertEqual(path.read_bytes(), b"original\r\n")
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_atomic_edit_preserves_metadata_and_symlink(self):
        path = self.root / "source"
        path.write_bytes(b"start\r\nfinish\r\n")
        path.chmod(0o751)
        check_xattr = False
        if hasattr(os, "setxattr"):
            try:
                os.setxattr(path, "user.indiecode_test", b"preserve")
                check_xattr = True
            except OSError:
                pass
        info = path.stat()
        link = self.root / "alias"
        link.symlink_to("source")
        with path.open("rb") as old_reader:
            result = file_ops.tool_edit("alias", old_text="start", new_text="changed")
            self.assertTrue(result.startswith("edited"), result)
            self.assertEqual(old_reader.read(), b"start\r\nfinish\r\n")
        self.assertTrue(link.is_symlink())
        self.assertEqual(path.read_bytes(), b"changed\r\nfinish\r\n")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o751)
        self.assertEqual((path.stat().st_uid, path.stat().st_gid), (info.st_uid, info.st_gid))
        if check_xattr:
            self.assertEqual(os.getxattr(path, "user.indiecode_test"), b"preserve")

    def test_stale_write_and_retargeted_symlink_require_read(self):
        original = self.root / "original"
        other = self.root / "other"
        original.write_text("one")
        other.write_text("one")
        link = self.root / "alias"
        link.symlink_to("original")
        token = _TOOL_CONTEXT.set({"runtime": SimpleNamespace(local_state={})})
        self.addCleanup(_TOOL_CONTEXT.reset, token)
        self.assertIn("one", file_ops.tool_read("alias"))
        original.write_text("two")
        self.assertIn("ERROR: stale file", file_ops.tool_write("alias", "overwrite"))
        self.assertEqual(original.read_text(), "two")
        file_ops.tool_read("alias")
        link.unlink()
        link.symlink_to("other")
        self.assertIn("ERROR: stale file", file_ops.tool_write("alias", "overwrite"))
        self.assertEqual(other.read_text(), "one")
        file_ops.tool_read("alias")
        self.assertTrue(file_ops.tool_write("alias", "updated").startswith("overwrote"))
        self.assertEqual(other.read_text(), "updated")
        self.assertEqual(original.read_text(), "two")

    def test_hard_rewind_unlinks_inside_and_outside_symlinks(self):
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        inside = repo / "tracked"
        outside = self.root / "outside"
        inside.write_text("checkpoint")
        outside.write_text("keep outside")
        ref = sessions.git_checkpoint("test", 1, cwd=repo)
        self.assertIsNotNone(ref)
        (repo / "inside-link").symlink_to(inside)
        (repo / "outside-link").symlink_to(outside)
        (repo / "broken-link").symlink_to("missing")
        unusual = repo / "extra\r\nfile"
        unusual.write_text("remove")
        inside.write_text("changed")
        result = sessions.git_rewind(ref, cwd=repo, hard=True)
        self.assertIn("deleted 4", result)
        self.assertEqual(inside.read_text(), "checkpoint")
        self.assertEqual(outside.read_text(), "keep outside")
        self.assertFalse(any(p.is_symlink() for p in repo.iterdir()))
        self.assertFalse(unusual.exists())

    def test_private_state_and_unique_sessions(self):
        first = sessions.Session(messages=[])
        self.addCleanup(first.close)
        second = sessions.Session(messages=[])
        self.addCleanup(second.close)
        self.assertNotEqual(first.path, second.path)
        first.append({"type": "message", "message": {"role": "user", "content": "hello"}})
        with self.assertRaises(RuntimeError):
            sessions.Session(path=first.path, messages=[])
        record = self.root / "state" / "settings" / "data.json"
        write_private_json(record, {"value": 1})
        spool = Path(file_ops.spool_output("private", "../../tag"))
        if os.name == "posix":
            for directory in (record.parent.parent, record.parent, STATE.SESSION_DIR, STATE.SPOOL_DIR):
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            for path in (first.path, first._lock, second.path, second._lock, record, spool):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(spool.parent, STATE.SPOOL_DIR)
        self.assertEqual(json.loads(record.read_text()), {"value": 1})
        first.close()
        with first.path.open("a", encoding="utf-8") as f:
            f.write("[]\n{")
        self.assertEqual(sessions.load_session(first.path)[-1]["content"], "hello")

    def test_bash_status_stdin_and_environment(self):
        command = 'read value || echo stdin-closed; printf "%s|%s\\n" "$INDIECODE_SERVER_API_KEY" "$INDIECODE_WORKER_PROMPT"; exit 7'
        with patch.dict(os.environ, {"INDIECODE_SERVER_API_KEY": "private-key",
                                     "INDIECODE_WORKER_PROMPT": "private-prompt"}):
            text = file_ops.tool_bash(command)
        result = ToolResult.from_text(text, tool="bash")
        self.assertEqual(result.metadata.get("exit_code"), 7)
        self.assertFalse(result.ok)
        self.assertIn("stdin-closed\n|", result.text)
        self.assertTrue(ToolResult.from_text(file_ops.tool_bash("exit 0"), tool="bash").ok)
        if shutil.which("bash"):
            self.assertIn("bash-found", file_ops.tool_bash("[[ a == a ]] && echo bash-found"))

    def test_background_log_has_a_disk_cap_and_tail(self):
        code = "import sys; sys.stdout.write('start\\n' + 'A' * 200000 + '\\nend\\n')"
        command = shlex.join([sys.executable, "-c", code])
        with patch.object(file_ops, "SPOOL_MAX_BYTES", 80_000):
            out = file_ops.tool_bash(command, background=True)
            self.assertIn("started background job", out)
            jid = out.split("job ", 1)[1].split(",", 1)[0]
            job = file_ops._BG_JOBS[jid]
            try:
                job["proc"].wait(timeout=5)
                job["reader"].join(timeout=5)
                self.assertFalse(job["reader"].is_alive())
                self.assertEqual(job["spool_path"].stat().st_size, 80_000)
                self.assertEqual(stat.S_IMODE(job["spool_path"].stat().st_mode), 0o600)
                output = file_ops.tool_jobs("read", jid)
                self.assertIn("log capped at 80000 bytes", output)
                self.assertIn("AAA", output)
                self.assertLess(len(output), file_ops.MAX_BYTES + 200)
            finally:
                file_ops.tool_jobs("kill", jid)
                file_ops._BG_JOBS.pop(jid)

    def test_read_and_search_bound_long_lines(self):
        path = self.root / "input:2:name"
        # The CRLF crosses a read boundary and the last line has no newline.
        path.write_bytes(b"needle" + b"x" * (65535 - 6) + b"\r\nneedle second\nthird")
        read = file_ops.tool_read(str(path), offset=2, limit=2)
        self.assertIn("2| needle second\n     3| third", read)
        self.assertIn("3 lines total", read)
        cropped = file_ops.tool_read(str(path))
        self.assertIn("truncated", cropped)
        self.assertLess(len(cropped.encode()), file_ops.MAX_BYTES + 200)
        found = json.loads(file_ops.tool_search("needle", str(path), format="json"))
        self.assertEqual([(m["file"], m["line"]) for m in found], [(str(path), 1), (str(path), 2)])
        self.assertEqual(found[1]["text"], "needle second")
        self.assertLessEqual(len(found[0]["text"]), 503)

    def test_search_limits_results_across_files(self):
        for i in range(5):
            (self.root / f"{i}.txt").write_text("needle\n")
        matches = json.loads(file_ops.tool_search("needle", max_results=2, format="json"))
        self.assertEqual(len(matches), 2)
        self.assertIn("capped after 2", file_ops.tool_search("needle", max_results=2))


if __name__ == "__main__":
    unittest.main()
