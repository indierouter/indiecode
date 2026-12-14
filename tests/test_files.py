#!/usr/bin/env python3
"""File, session, and subprocess regressions. Run with python3 tests/test_files.py."""

import errno
import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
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

    def test_fuzzy_replace_multiline_boundaries_and_crlf(self):
        # (a) N-to-1 multi-line edits must not duplicate new_lines[0]
        self.assertEqual(file_ops._fuzzy_replace("foo  \nbar\n", "foo\nbar", "baz"), ("baz\n", None))
        self.assertEqual(
            file_ops._fuzzy_replace("pre foo  \nmid\nbar suf\n", "foo\nmid\nbar", "X"),
            ("pre X suf\n", None),
        )
        # (b) Leading/trailing newlines must not jump across line boundaries or wrap indices
        self.assertEqual(
            file_ops._fuzzy_replace("foo  \nbar\nbaz\n", "foo\n", "FOO\n"),
            ("FOO\nbar\nbaz\n", None),
        )
        self.assertEqual(
            file_ops._fuzzy_replace("foo  \n", "foo\n", "FOO\n"),
            ("FOO\n", None),
        )
        self.assertEqual(
            file_ops._fuzzy_replace("a  \nfoo\n", "\nfoo", "\nFOO"),
            ("a  \nFOO\n", None),
        )
        self.assertEqual(
            file_ops._fuzzy_replace("a  \r\nfoo\r\n", "\nfoo", "\nFOO"),
            ("a  \r\nFOO\r\n", None),
        )
        self.assertEqual(
            file_ops._fuzzy_replace("a\n  \nb\n", "\n\n", "\n"),
            ("a\nb\n", None),
        )
        self.assertEqual(
            file_ops._fuzzy_replace("foo  \nfoo\n", "foo\n", "FOO\n"),
            (None, "ambiguous"),
        )
        # (c) CRLF / CR in replacement must not double \r
        self.assertEqual(
            file_ops._fuzzy_replace("foo  \r\nbar\r\n", "foo\nbar", "x\r\ny"),
            ("x\r\ny\r\n", None),
        )
        self.assertEqual(
            file_ops._fuzzy_replace("foo  \r\nbar\r\n", "foo\nbar", "x\ry"),
            ("x\r\ny\r\n", None),
        )
        self.assertEqual(
            file_ops._fuzzy_replace("foo  \nbar\n", "foo\nbar", "x\r\ny"),
            ("x\ny\n", None),
        )
        # End-to-end via tool_edit
        path = self.root / "fuzzy.txt"
        path.write_bytes(b"foo  \r\nbar\r\n")
        res = file_ops.tool_edit("fuzzy.txt", old_text="foo\nbar", new_text="x\r\ny")
        self.assertTrue(res.startswith("edited"), res)
        self.assertEqual(path.read_bytes(), b"x\r\ny\r\n")

    def test_copy_edit_metadata_filters_xattrs_and_handles_fchown_eperm(self):
        path = self.root / "meta.txt"
        path.write_text("before\n")
        real_fstat = os.fstat
        copied = []
        fchown_calls = []

        def fake_listxattr(target, *, follow_symlinks=True):
            return ["security.selinux", "system.posix_acl_access", "trusted.x", "user.keep", "user.bad"]

        def fake_getxattr(target, name, *, follow_symlinks=True):
            self.assertTrue(name.startswith("user."), f"non-user xattr read: {name}")
            if name == "user.bad":
                raise PermissionError(errno.EACCES, "denied")
            return b"val"

        def fake_setxattr(staged, name, value, *, follow_symlinks=True):
            self.assertTrue(name.startswith("user."), f"non-user xattr written: {name}")
            copied.append((name, value))

        target_ino = path.stat().st_ino

        def fake_fstat(fd):
            st = real_fstat(fd)
            if st.st_ino == target_ino:
                return st
            return SimpleNamespace(
                st_dev=st.st_dev, st_ino=st.st_ino, st_mode=st.st_mode,
                st_size=st.st_size, st_mtime_ns=st.st_mtime_ns, st_ctime_ns=st.st_ctime_ns,
                st_uid=st.st_uid + 1, st_gid=st.st_gid + 1,
            )

        def fake_fchown(fd, uid, gid):
            fchown_calls.append((uid, gid))
            raise PermissionError(errno.EPERM, "not permitted")

        with (patch.object(file_ops.os, "listxattr", side_effect=fake_listxattr, create=True),
              patch.object(file_ops.os, "getxattr", side_effect=fake_getxattr, create=True),
              patch.object(file_ops.os, "setxattr", side_effect=fake_setxattr, create=True),
              patch.object(file_ops.os, "fstat", side_effect=fake_fstat),
              patch.object(file_ops.os, "fchown", side_effect=fake_fchown, create=True)):
            res = file_ops.tool_edit("meta.txt", old_text="before", new_text="after")
        self.assertTrue(res.startswith("edited"), res)
        self.assertEqual(path.read_text(), "after\n")
        self.assertEqual(copied, [("user.keep", b"val")])
        self.assertEqual(len(fchown_calls), 2)
        self.assertEqual(fchown_calls[1][0], -1)

        # Unsupported xattr filesystem (EOPNOTSUPP) must not break writes
        with patch.object(file_ops.os, "listxattr", side_effect=OSError(errno.EOPNOTSUPP, "unsupported"), create=True):
            res = file_ops.tool_write("meta.txt", "final\n")
        self.assertTrue(res.startswith("overwrote"), res)
        self.assertEqual(path.read_text(), "final\n")

    def test_kill_process_tree_signals_before_reap_and_handles_eperm(self):
        if os.name != "posix":
            self.skipTest("POSIX process groups only")
        # Already-reaped process must never invoke os.killpg (no PID reuse race)
        done = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        done.wait(timeout=5)
        with patch.object(file_ops.os, "killpg") as killpg:
            file_ops._kill_process_tree(done)
        killpg.assert_not_called()

        # Live process: SIGTERM is sent before reaping, and clean exit does not send SIGKILL after reap
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        events = []
        real_killpg = os.killpg

        def spy_killpg(pgid, sig):
            events.append((sig, proc.returncode))
            return real_killpg(pgid, sig)

        with patch.object(file_ops.os, "killpg", side_effect=spy_killpg):
            file_ops._kill_process_tree(proc)
        self.assertEqual(events, [(signal.SIGTERM, None)])
        self.assertIsNotNone(proc.returncode)

        # PermissionError from os.killpg is caught cleanly and process is still reaped
        proc2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(lambda: proc2.kill() if proc2.poll() is None else None)
        with patch.object(file_ops.os, "killpg", side_effect=PermissionError(errno.EPERM, "eperm")):
            file_ops._kill_process_tree(proc2)
        self.assertIsNotNone(proc2.returncode)

    def test_tool_write_omits_diff_when_multibyte_before_exceeds_limit(self):
        path = self.root / "utf8.txt"
        # 60 3-byte UTF-8 chars = 180 bytes (> 128), while decoded str is only 60 chars (<= 128)
        path.write_text("漢" * 60 + "\n", encoding="utf-8")
        with patch.object(file_ops, "DIFF_MAX_INPUT", 128):
            res = file_ops.tool_write("utf8.txt", "small\n")
        self.assertIn("[diff omitted: file exceeds preview size limit]", res)
        self.assertNotIn("@@", res)
        self.assertEqual(path.read_text(encoding="utf-8"), "small\n")

    def test_confirmation_preview_accepts_json_string_and_single_dict_edits(self):
        path = self.root / "preview.txt"
        path.write_text("a=1\nb=2\n")
        p1 = file_ops.confirmation_preview("edit", {
            "path": "preview.txt", "edits": {"oldText": "a=1", "newText": "a=9"}})
        self.assertIn("-a=1", p1)
        self.assertIn("+a=9", p1)
        p2 = file_ops.confirmation_preview("edit", {
            "path": "preview.txt", "edits": json.dumps([{"oldText": "b=2", "newText": "b=8"}])})
        self.assertIn("-b=2", p2)
        self.assertIn("+b=8", p2)
        p3 = file_ops.confirmation_preview("edit", {
            "path": "preview.txt", "edits": json.dumps({"oldText": "a=1", "newText": "a=7"})})
        self.assertIn("-a=1", p3)
        self.assertIn("+a=7", p3)
        self.assertEqual(
            file_ops.confirmation_preview("edit", {"path": "preview.txt", "edits": "{bad json"}),
            "",
        )
        self.assertEqual(path.read_text(), "a=1\nb=2\n")

    def test_tool_ls_handles_broken_symlinks(self):
        (self.root / "normal.txt").write_text("ok")
        (self.root / "subdir").mkdir()
        (self.root / "good_link").symlink_to("normal.txt")
        (self.root / "broken_link").symlink_to("does_not_exist")
        (self.root / "loop_a").symlink_to("loop_b")
        (self.root / "loop_b").symlink_to("loop_a")
        listing = file_ops.tool_ls(".")
        self.assertFalse(listing.startswith("ERROR:"), listing)
        self.assertIn("normal.txt (2B)", listing)
        self.assertIn("subdir/", listing)
        self.assertIn("good_link (2B)", listing)
        self.assertIn("broken_link -> does_not_exist (broken symlink)", listing)
        self.assertIn("loop_a -> loop_b (broken symlink)", listing)
        direct = file_ops.tool_ls("broken_link")
        self.assertIn("broken symlink", direct)

    def test_search_clamps_negative_context_and_terminates_promptly_when_capped(self):
        (self.root / "a.txt").write_text("one\ntarget\nthree\n")
        res = file_ops.tool_search("target", context=-2, before=-1, after=-5)
        self.assertFalse(res.startswith("ERROR:"), res)
        self.assertIn("target", res)
        # Capped search must terminate a slow subprocess promptly instead of waiting for EOF
        script = "import sys, time\nfor i in range(3): print(f'match {i}', flush=True)\ntime.sleep(30)\n"
        started = time.monotonic()
        _, rows, _, capped = file_ops._capture_search([sys.executable, "-c", script], 2, False, False)
        elapsed = time.monotonic() - started
        self.assertTrue(capped)
        self.assertEqual(rows, ["match 0", "match 1"])
        self.assertLess(elapsed, 3.0)

    def test_git_env_sanitization_and_config_flags(self):
        repo = self.root / "git_env_repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "f.txt").write_text("v1\n")
        subprocess.run(["git", "add", "f.txt"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", "commit", "-qm", "init"],
                       cwd=repo, check=True)
        (repo / "f.txt").write_text("v2\n")
        # Repo-local diff.external must be overridden by -c diff.external=
        subprocess.run(["git", "config", "diff.external", "/bin/false"], cwd=repo, check=True)
        with (patch.dict(STATE.PROVIDERS, {"custom": {"api_key_env": "CUSTOM_SECRET_KEY"}}),
              patch.dict(os.environ, {
                  "INDIECODE_API_KEY": "k1", "HARNESS_API_KEY": "k2",
                  "INDIECODE_SERVER_API_KEY": "k3", "INDIECODE_WORKER_PROMPT": "p1",
                  "OPENAI_API_KEY": "k4", "CUSTOM_SECRET_KEY": "k5",
                  "GIT_EXTERNAL_DIFF": "/bin/false", "GIT_DIFF_OPTS": "--bogus-opt",
              })):
            env = sessions._sanitized_git_env()
            for stripped in ("INDIECODE_API_KEY", "HARNESS_API_KEY", "INDIECODE_SERVER_API_KEY",
                             "INDIECODE_WORKER_PROMPT", "OPENAI_API_KEY", "CUSTOM_SECRET_KEY",
                             "GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS"):
                self.assertNotIn(stripped, env)
            diff = sessions._git(["diff", "--stat"], repo)
            self.assertEqual(diff.returncode, 0, diff.stderr)
            self.assertIn("f.txt", diff.stdout)
            with patch.object(STATE, "BASH_INHERIT_API_KEYS", True):
                env_inherit = sessions._sanitized_git_env()
                self.assertEqual(env_inherit.get("OPENAI_API_KEY"), "k4")
                self.assertEqual(env_inherit.get("CUSTOM_SECRET_KEY"), "k5")
                for always_stripped in ("INDIECODE_SERVER_API_KEY", "INDIECODE_WORKER_PROMPT",
                                        "GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS"):
                    self.assertNotIn(always_stripped, env_inherit)

    def test_sessions_export_list_stat_race_and_gc_stale_locks(self):
        sess = sessions.Session(messages=[])
        self.addCleanup(sess.close)
        sess.append({"type": "message", "message": {"role": "user", "content": "hi"}})
        # Relative path with spaces resolves against STATE.CWD (not os.getcwd())
        export_dir = self.root / "my exports"
        export_dir.mkdir()
        out = sessions.cmd_sessions("export my exports/saved session.jsonl", sess)
        self.assertIn("exported current session to", out)
        exported = export_dir / "saved session.jsonl"
        self.assertTrue(exported.exists())
        self.assertEqual(exported.read_bytes(), sess.path.read_bytes())
        # Missing parent dir returns clean ERROR instead of raising OSError
        err = sessions.cmd_sessions("export nonexistent_dir/out.jsonl", sess)
        self.assertTrue(err.startswith("ERROR:"), err)
        # Concurrent FileNotFoundError during list_sessions / cmd_sessions listing is tolerated
        vanished = STATE.SESSION_DIR / "vanished.jsonl"
        vanished.write_text("{}\n")
        real_stat = Path.stat

        def flaky_stat(path_self, *args, **kwargs):
            if path_self == vanished:
                raise FileNotFoundError(path_self)
            return real_stat(path_self, *args, **kwargs)

        with patch.object(Path, "stat", flaky_stat):
            listed = sessions.list_sessions()
            self.assertIn(sess.path, listed)
            self.assertNotIn(vanished, listed)
        with patch.object(sessions, "list_sessions", return_value=[vanished, sess.path]), \
                patch.object(Path, "stat", flaky_stat):
            listing = sessions.cmd_sessions("", sess)
            self.assertIn(sess.path.stem, listing)
            self.assertNotIn("vanished", listing)
        vanished.unlink()
        # gc_state cleans stale .lock files while keeping active locks and accurate session counts
        stale_paired = STATE.SESSION_DIR / "old_sess.jsonl"
        stale_paired.write_text("{}\n")
        stale_paired_lock = sessions._session_lock_path(stale_paired)
        stale_paired_lock.write_text("99999999")
        orphan_lock = STATE.SESSION_DIR / "orphan.lock"
        orphan_lock.write_text("99999999")
        live_lock = STATE.SESSION_DIR / "live_other.lock"
        live_lock.write_text(str(os.getpid()))
        ancient = time.time() - 60 * 86400
        os.utime(stale_paired, (ancient, ancient))
        ns, nb = sessions.gc_state(days=30, current=sess.path)
        self.assertEqual((ns, nb), (1, 0))
        self.assertFalse(stale_paired.exists())
        self.assertFalse(stale_paired_lock.exists())
        self.assertFalse(orphan_lock.exists())
        self.assertTrue(live_lock.exists())
        self.assertTrue(sess._lock.exists())
        live_lock.unlink()


if __name__ == "__main__":
    unittest.main()
