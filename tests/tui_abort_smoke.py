#!/usr/bin/env python3
"""Abort mid-stream in the TUI, then send a follow-up turn. The follow-up
must succeed (proves no dangling tool_calls / broken history after abort)."""
import os, pty, select, sys, time, signal, tempfile
from pathlib import Path

HARNESS = os.environ.get("HARNESS_PY", str(Path(__file__).resolve().parent.parent / "harness.py"))
home = tempfile.TemporaryDirectory()
env = dict(os.environ, INDIECODE_HOME=home.name, HARNESS_MODEL="qwen4-35b-a3b-iq8r", TERM="xterm-256color")
pid, fd = pty.fork()
if pid == 0:
    signal.signal(signal.SIGINT, signal.SIG_DFL)  # simulate a foreground shell
    os.chdir(home.name)
    os.execvpe("python3", ["python3", HARNESS], env)

import struct, fcntl, termios
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', 30, 100, 0, 0))
os.set_blocking(fd, False)
buf = b""
phase = 0
t0 = time.time()
abort_at = None
while time.time() - t0 < 120:
    r, _, _ = select.select([fd], [], [], 0.2)
    if r:
        try:
            data = os.read(fd, 65536)
        except OSError:
            break
        if not data:
            break
        buf += data
    now = time.time() - t0
    if phase == 0 and b"indiecode" in buf and now > 2:
        # tool-forcing long task so abort lands mid tool round
        os.write(fd, b"Run bash 'sleep 3 && echo done' then count from 1 to 300 slowly, one number per line.\r")
        phase = 1
    elif phase == 1 and (b"exit 0" in buf or any(b"[exit 0]" in journal.read_bytes()
            for journal in Path(home.name, "sessions").glob("*.jsonl"))):
        # A frame diff can split the tool chip into separate terminal writes.
        # The journal confirms the completed tool independently of repaint timing.
        os.write(fd, b"\x03")
        abort_at = now
        phase = 2
    elif phase == 2 and b"aborted" in buf and now > abort_at + 1:
        os.write(fd, b"What is 2+2? Spell it in one capitalized English word.\r")
        phase = 3
    elif phase == 3 and b"Four" in buf:
        time.sleep(0.5)
        os.write(fd, b"\x03")
        time.sleep(0.2)  # PTY ISIG coalesces simultaneous Ctrl-C signals
        os.write(fd, b"\x03")  # double Ctrl-C quit when idle
        phase = 4
    elif phase == 4 and b"\x1b[?1049l" in buf:
        break

try:
    os.kill(pid, signal.SIGKILL)
except ProcessLookupError:
    pass
os.waitpid(pid, 0)
home.cleanup()
ok = phase == 4 and b"aborted" in buf and b"Four" in buf and b"\x1b[?1049l" in buf
print("ABORT-RECOVERY PTY:", "PASS" if ok else "FAIL",
      f"(aborted={b'aborted' in buf}, followup answered={b'Four' in buf}, phase={phase})")
if not ok:
    print(buf[-3000:].decode("utf-8", "replace"))
sys.exit(0 if ok else 1)