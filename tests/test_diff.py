"""Git review and interactive approval with isolated repositories and a PTY."""
import io
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from indiecode import diff as diff_mod
ENTRY = "from indiecode.diff import run_cli; import sys; sys.exit(run_cli(sys.argv[1:]))"


@unittest.skipUnless(shutil.which("git"), "Git is not installed")
class DiffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        parent = Path(tmp.name)
        self.work = parent / "work"
        self.work.mkdir()
        self.home = parent / "home"
        self.home.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(HOME=str(self.home), PYTHONPATH=str(ROOT), GIT_CONFIG_NOSYSTEM="1", TERM="dumb")
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Diff Test")
        self.initial = "".join(f"line {n}\n" for n in range(1, 35))
        self.source = self.work / "source.txt"
        self.source.write_text(self.initial)
        self.git("add", "source.txt")
        self.git("commit", "-qm", "initial")

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", *args], cwd=cwd or self.work, env=self.env, timeout=10)

    def cli(self, *args, code=0, data=b"", cwd=None):
        result = subprocess.run([sys.executable, "-c", ENTRY, *args], cwd=cwd or self.work, env=self.env,
                                input=data, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        return result

    def pty_cli(self, actions, *args, cwd=None, code=0):
        import pty

        master, slave = pty.openpty()
        process = subprocess.Popen([sys.executable, "-c", ENTRY, *args], cwd=cwd or self.work, env=self.env,
                                   stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        transcript = b""
        search_from = 0
        try:
            for prompt, reply, before in actions:
                deadline = time.monotonic() + 5
                while prompt not in transcript[search_from:]:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
                        self.fail(f"Missing prompt {prompt!r} in {transcript!r}")
                    try:
                        transcript += os.read(master, 65536)
                    except OSError:
                        self.fail(f"Missing prompt {prompt!r} in {transcript!r}")
                search_from = transcript.index(prompt, search_from) + len(prompt)
                if before:
                    before()
                os.write(master, reply)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and select.select([master], [], [], 0.25)[0]:
                try:
                    transcript += os.read(master, 65536)
                except OSError:
                    break
            self.assertEqual(process.wait(timeout=5), code, transcript)
            return transcript
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            os.close(master)

    def test_shows_staged_unstaged_and_literal_paths(self):
        self.source.write_text("staged content\n")
        self.git("add", "source.txt")
        self.source.write_text("unstaged content\n")
        new = self.work / "[new]*.txt"
        new.write_text("untracked\n")
        self.assertIn(b"+unstaged content", self.cli().stdout)
        self.assertIn(b"[new]*.txt", self.cli().stdout)
        self.assertIn(b"+staged content", self.cli("--staged").stdout)
        self.assertNotIn(b"[new]*.txt", self.cli("--staged").stdout)
        filtered = self.cli("--", new.name).stdout
        self.assertIn(b"[new]*.txt", filtered)
        self.assertNotIn(b"unstaged content", filtered)
        self.source.write_text("\x1b[2Jdisplay\n")
        output = self.cli("source.txt").stdout
        self.assertIn(b"\\x1b[2Jdisplay", output)
        self.assertNotIn(b"\x1b", output)

    def test_patch_check_apply_conflict_and_index(self):
        modified = self.initial.replace("line 2\n", "changed\n")
        self.source.write_text(modified)
        body = self.git("diff", "--binary")
        patch = self.home / "change.patch"
        patch.write_bytes(body)
        self.source.write_text(self.initial)
        self.assertIn(b"Patch applies cleanly", self.cli("apply", str(patch), "--check").stdout)
        self.assertEqual(self.source.read_text(), self.initial)
        self.assertIn(b"Interactive approval requires", self.cli("apply", str(patch), code=1).stderr)
        self.assertTrue(self.cli("apply", "-", "--yes", "--index", data=body).stdout.endswith(b"Patch applied.\n"))
        self.assertEqual(self.source.read_text(), modified)
        self.assertIn(b"+changed", self.git("diff", "--cached"))
        conflict = self.cli("apply", str(patch), "--yes", code=1)
        self.assertIn(b"patch does not apply", conflict.stderr)
        self.assertEqual(self.source.read_text(), modified)

    def test_read_only_environment_allows_preview_and_blocks_mutation(self):
        self.env["INDIECODE_ENVIRONMENT"] = "production"
        modified = self.initial.replace("line 2\n", "changed\n")
        self.source.write_text(modified)
        body = self.git("diff", "--binary")
        self.assertIn(b"+changed", self.cli().stdout)
        self.assertIn(b"read-only", self.cli("stage", code=1).stderr)
        self.source.write_text(self.initial)
        self.assertIn(b"Patch applies cleanly", self.cli("apply", "-", "--check", data=body).stdout)
        self.assertIn(b"read-only", self.cli("apply", "-", "--yes", data=body, code=1).stderr)
        self.assertEqual(self.source.read_text(), self.initial)

    @unittest.skipUnless(os.name == "posix", "interactive smoke requires a POSIX PTY")
    def test_file_approval_stages_the_reviewed_snapshot(self):
        self.source.write_text(self.initial.replace("line 2\n", "approved text\n"))
        new = self.work / "untracked.txt"
        new.write_text("new file\n")

        def concurrent_change():
            self.source.write_text(self.initial.replace("line 2\n", "later edit\n"))

        output = self.pty_cli([
            (b"Stage 'source.txt'?", b"y\n", concurrent_change),
            (b"Stage 'untracked.txt'?", b"n\n", None),
        ], "stage")
        self.assertIn(b"+approved text", output)
        self.assertIn(b"+new file", output)
        self.assertIn(b"+approved text", self.git("diff", "--cached"))
        self.assertNotIn(b"later edit", self.git("diff", "--cached"))
        self.assertIn(b"+later edit", self.git("diff"))
        self.assertFalse(self.git("ls-files", "untracked.txt"))

    @unittest.skipUnless(os.name == "posix", "interactive smoke requires a POSIX PTY")
    def test_file_and_hunk_approval_from_subdirectory(self):
        folder = self.work / "nested"
        folder.mkdir()
        new = folder / "new file.txt"
        new.write_text("untracked text\n")
        self.pty_cli([(b"Stage 'nested/new file.txt'?", b"y\n", None)], "stage", new.name, cwd=folder)
        self.assertIn(b"+untracked text", self.git("diff", "--cached"))
        edited = self.initial.replace("line 2\n", "first changed\n").replace("line 31\n", "second changed\n")
        self.source.write_text(edited)
        self.pty_cli([
            (b"Stage this hunk", b"y\n", None),
            (b"Stage this hunk", b"n\n", None),
        ], "stage", "--hunk", "source.txt")
        staged = self.git("diff", "--cached")
        self.assertIn(b"+first changed", staged)
        self.assertNotIn(b"+second changed", staged)

    @unittest.skipUnless(os.name == "posix", "interactive smoke requires a POSIX PTY")
    def test_patch_approval_and_decline(self):
        self.source.write_text(self.initial.replace("line 2\n", "patched\n"))
        patch = self.home / "change.patch"
        patch.write_bytes(self.git("diff"))
        self.source.write_text(self.initial)
        self.pty_cli([(b"Apply patch", b"n\n", None)], "apply", str(patch), code=1)
        self.assertEqual(self.source.read_text(), self.initial)
        self.pty_cli([(b"Apply patch", b"y\n", None)], "apply", str(patch))
        self.assertIn("patched", self.source.read_text())

    @unittest.skipUnless(os.name == "posix", "interactive smoke requires a POSIX PTY")
    def test_diff_relative_true_and_prompt_does_not_bleed(self):
        self.git("config", "diff.relative", "true")
        folder = self.work / "nested"
        folder.mkdir()
        tracked = folder / "tracked.txt"
        tracked.write_text("before\n")
        self.git("add", "nested/tracked.txt")
        self.git("commit", "-qm", "add nested")
        tracked.write_text("after\n")
        self.pty_cli([(b"Stage 'nested/tracked.txt'?", b"y\n", None)], "stage", cwd=folder)
        self.assertIn(b"+after", self.git("diff", "--cached"))

        # Excess characters past 64 bytes on one prompt line must not bleed into the next prompt.
        self.source.write_text(self.initial.replace("line 2\n", "first\n"))
        extra = self.work / "untracked.txt"
        extra.write_text("second\n")
        self.pty_cli([
            (b"Stage 'source.txt'?", b"n" + (b" " * 80) + b"y\n", None),
            (b"Stage 'untracked.txt'?", b"n\n", None),
        ], "stage")
        self.assertNotIn(b"+first", self.git("diff", "--cached"))
        self.assertFalse(self.git("ls-files", "untracked.txt"))

    @unittest.skipUnless(os.name == "posix", "FIFO and symlink tests require POSIX")
    def test_stage_skips_fifo_and_handles_symlink_to_dir_and_nested_repo(self):
        os.mkfifo(self.work / "my_fifo")
        real_dir = self.work / "real_dir"
        real_dir.mkdir()
        (real_dir / "inside.txt").write_text("inside\n")
        (self.work / "dir_link").symlink_to("real_dir")
        nested_repo = self.work / "nested_repo"
        nested_repo.mkdir()
        self.git("init", "-q", cwd=nested_repo)
        (nested_repo / "a.txt").write_text("nested\n")
        self.git("config", "user.email", "test@example.invalid", cwd=nested_repo)
        self.git("config", "user.name", "Diff Test", cwd=nested_repo)
        self.git("add", "a.txt", cwd=nested_repo)
        self.git("commit", "-qm", "nested", cwd=nested_repo)
        plain = self.work / "plain.txt"
        plain.write_text("plain\n")

        output = self.pty_cli([
            (b"Stage 'dir_link'?", b"y\n", None),
            (b"Stage 'plain.txt'?", b"y\n", None),
            (b"Stage 'real_dir/inside.txt'?", b"n\n", None),
        ], "stage")
        self.assertIn(b"Skipping nested Git repository 'nested_repo/'", output)
        self.assertNotIn(b"Skipping nested Git repository 'dir_link'", output)
        self.assertTrue(self.git("ls-files", "-s", "dir_link").startswith(b"120000 "))
        self.assertIn(b"+plain", self.git("diff", "--cached"))

        # Directly exercise lstat special-file and directory checks even on Git versions
        # whose ls-files omits FIFOs (or if a file is swapped to a FIFO before diff --no-index).
        buf = io.StringIO()
        real_capture = diff_mod._capture

        def guarded_capture(cwd, *args, **kwargs):
            if args and args[0] == "diff" and "--no-index" in args:
                raise AssertionError(f"diff --no-index called on special/dir entry: {args}")
            return real_capture(cwd, *args, **kwargs)

        with patch.object(diff_mod, "_terminal"), \
             patch.object(diff_mod, "_require_writable_profile"), \
             patch.object(diff_mod, "_untracked", return_value=["my_fifo", "nested_repo"]), \
             patch.object(diff_mod, "_capture", side_effect=guarded_capture), \
             patch("sys.stdout", buf):
            self.assertEqual(diff_mod._stage(self.work, [], False), 0)
        self.assertIn("Skipping special file 'my_fifo'.", buf.getvalue())
        self.assertIn("Skipping nested Git repository 'nested_repo'.", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
