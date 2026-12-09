#!/usr/bin/env python3
"""Deterministic pty regression: Ctrl-C during a 30s bash tool, then recover."""
import fcntl
import os
import pty
import select
import signal
import struct
import sys
import tempfile
import termios
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_openai import FakeOpenAI

HARNESS = Path(__file__).resolve().parent.parent / "harness.py"
with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as cwd:
    with FakeOpenAI() as fake:
        env = dict(os.environ, HARNESS_HOME=home, HARNESS_CWD=cwd,
                   HARNESS_BASE_URL=fake.base_url, HARNESS_MODEL="fake-model",
                   TERM="xterm-256color")
        pid, fd = pty.fork()
        if pid == 0:
            os.execvpe(sys.executable, [sys.executable, str(HARNESS)], env)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        os.set_blocking(fd, False)
        buf = b""
        phase = 0
        started = time.monotonic()
        aborted_at = None
        try:
            while time.monotonic() - started < 30:
                ready, _, _ = select.select([fd], [], [], 0.1)
                if ready:
                    try:
                        data = os.read(fd, 65536)
                    except OSError:
                        break
                    if not data:
                        break
                    buf += data
                now = time.monotonic()
                if phase == 0 and b"indiecode" in buf and now - started > 0.5:
                    os.write(fd, b"sleep 30\r")
                    phase = 1
                elif phase == 1 and "⚙ bash".encode() in buf:
                    time.sleep(0.3)
                    os.write(fd, b"\x03")
                    aborted_at = now
                    phase = 2
                elif phase == 2 and b"aborted" in buf and now > aborted_at + 0.3:
                    os.write(fd, b"What is 2+2?\r")
                    phase = 3
                elif phase == 3 and b"Four" in buf:
                    os.write(fd, b"\x03\x03")
                    phase = 4
                elif phase == 4 and b"\x1b[?1049l" in buf:
                    break
        finally:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)
        ok = phase == 4 and b"aborted" in buf and b"Four" in buf
        print("TOOL-ABORT PTY:", "PASS" if ok else "FAIL", f"phase={phase}")
        if not ok:
            print(buf[-4000:].decode("utf-8", "replace"))
        sys.exit(0 if ok else 1)
