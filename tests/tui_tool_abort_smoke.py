#!/usr/bin/env python3
"""Deterministic pty regression: Ctrl-C during a 30s bash tool, then recover."""
import fcntl
import json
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


def recorded_tool_call(session_dir, call_id):
    for path in session_dir.glob("*.jsonl"):
        for line in path.read_text().splitlines():
            try:
                message = json.loads(line).get("message", {})
            except json.JSONDecodeError:
                continue
            if any(call["id"] == call_id for call in message.get("tool_calls", [])):
                return True
    return False


with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as cwd:
    with FakeOpenAI() as fake:
        env = dict(os.environ, HOME=home, INDIECODE_HOME=home, INDIECODE_CWD=cwd,
                   INDIECODE_BASE_URL=fake.base_url, INDIECODE_MODEL="fake-model",
                   INDIECODE_PROVIDER="env", INDIECODE_MODE="edit",
                   TERM="xterm-256color")
        session_dir = Path(home) / "sessions"
        pid, fd = pty.fork()
        if pid == 0:
            # A background test runner may inherit SIG_IGN from its shell.
            # Match a foreground terminal launch before starting Python.
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            os.execvpe(sys.executable, [sys.executable, str(HARNESS)], env)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        os.set_blocking(fd, False)
        buf = b""
        phase = 0
        started = time.monotonic()
        aborted_at = None
        try:
            while time.monotonic() - started < 15:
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
                elif phase == 1 and recorded_tool_call(session_dir, "call_sleep"):
                    time.sleep(0.3)
                    os.write(fd, b"\x03")
                    aborted_at = now
                    phase = 2
                elif phase == 2 and b"aborted" in buf and now > aborted_at + 0.3:
                    os.write(fd, b"What is 2+2?\r")
                    phase = 3
                elif phase == 3 and b"Four" in buf:
                    os.write(fd, b"/quit\r")
                    phase = 4
                elif phase == 4 and b"\x1b[?1049l" in buf:
                    break
        finally:
            os.close(fd)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)
        ok = phase == 4 and b"aborted" in buf and b"Four" in buf and b"\x1b[?1049l" in buf
        print("TOOL-ABORT PTY:", "PASS" if ok else "FAIL", f"phase={phase}")
        if not ok:
            print(repr(buf[-800:]))
        sys.exit(0 if ok else 1)
