#!/usr/bin/env python3
"""Minimal pty smoke test: launch the TUI, send a prompt, expect streamed
output containing 'Four', then Ctrl-C to quit and verify clean teardown."""
import os, pty, select, sys, time, signal, tempfile
from pathlib import Path

HARNESS = os.environ.get("HARNESS_PY", str(Path(__file__).resolve().parent.parent / "harness.py"))
env = dict(os.environ, HARNESS_MODEL="qwen4-35b-a3b-iq8r", TERM="xterm-256color")
workspace = tempfile.TemporaryDirectory()
pid, fd = pty.fork()
if pid == 0:
    signal.signal(signal.SIGINT, signal.SIG_DFL)  # simulate a foreground shell
    os.chdir(workspace.name)
    os.execvpe("python3", ["python3", HARNESS], env)

import struct, fcntl, termios
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', 30, 100, 0, 0))
os.set_blocking(fd, False)
buf = b""
start = time.time()
sent = False
exited_alt = quitting = False
while time.time() - start < 90:
    r, _, _ = select.select([fd], [], [], 0.2)
    if r:
        try:
            data = os.read(fd, 65536)
        except OSError:
            break
        if not data:
            break
        buf += data
    if not sent and b"indiecode" in buf and time.time() - start > 2:
        os.write(fd, b"What is 2+2? Answer in one word.\r")
        sent = True
    answered = b"Four" in buf or b"4          " in buf
    if sent and answered and not quitting:
        quitting = True
        time.sleep(1)  # let it settle
        os.write(fd, b"\x03")
        time.sleep(0.2)  # PTY ISIG coalesces simultaneous Ctrl-C signals
        os.write(fd, b"\x03")  # double Ctrl-C when idle -> quit
    if b"\x1b[?1049l" in buf:  # left alt screen = clean teardown
        exited_alt = True
        break

try:
    os.kill(pid, signal.SIGKILL)
except ProcessLookupError:
    pass
os.waitpid(pid, 0)
workspace.cleanup()
ok = answered and exited_alt
print("TUI PTY SMOKE:", "PASS" if ok else "FAIL",
      f"(got answer={answered}, clean teardown={exited_alt}, {len(buf)} bytes)")
sys.exit(0 if ok else 1)