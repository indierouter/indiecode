#!/usr/bin/env python3
"""Pty smoke: markdown rendering in the TUI. Asks for a heading + bold +
code fence; then forces a FULL repaint (resize + no-op wheel key) and asserts
the final screen: styled content present, raw
markdown markers absent. (Negative checks must run against a full repaint:
during streaming, partial deltas like '##' before ' Result' render briefly
and their bytes stay in the captured stream even though the screen moved on.)"""
import os, pty, select, signal, struct, fcntl, termios, time, sys
from pathlib import Path

HARNESS = os.environ.get("HARNESS_PY", str(Path(__file__).resolve().parent.parent / "harness.py"))
env = dict(os.environ, HARNESS_MODEL="qwen4-35b-a3b-iq8r", TERM="xterm-256color")
pid, fd = pty.fork()
if pid == 0:
    signal.signal(signal.SIGINT, signal.SIG_DFL)  # simulate a foreground shell
    os.chdir("/tmp")
    os.execvpe("python3", ["python3", HARNESS], env)

fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
os.set_blocking(fd, False)
buf = b""
marks = {}

def pump(sec):
    global buf
    end = time.time() + sec
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], 0.1)
        if r:
            try:
                d = os.read(fd, 65536)
                if not d:
                    break
                buf += d
            except OSError:
                break

pump(3)
os.write(fd, (b"Reply using markdown exactly like this: a level-2 heading "
              b"with the word Result, one sentence containing a bold word "
              b"marked with double asterisks, a python code fence containing "
              b"print('done'), and a two-column markdown table with columns "
              b"Tool and Verdict containing one row: read / ok. Nothing else.\r"))
pump(45)
marks["answered"] = b"Result" in buf and b"print('done')" in buf

# full repaint: resize + no-op wheel event wakes the blocked render loop
mark = len(buf)
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 31, 100, 0, 0))
os.write(fd, b"\x1b[<65;1;1M")
pump(1.5)
screen = buf[mark:]
marks["heading_rendered"] = b"Result" in screen
marks["code_rendered"] = b"print('done')" in screen
marks["no_raw_bold"] = b"**" not in screen
marks["no_raw_heading"] = b"##" not in screen
marks["no_raw_fence"] = b"```" not in screen
# table: box-drawing bars on screen, raw pipes gone
marks["table_rendered"] = b"Verdict" in screen and b"\xe2\x94\x82" in screen
marks["no_raw_table"] = b"|---" not in screen and b"| Tool" not in screen

os.write(fd, b"\x03")
time.sleep(0.2)  # PTY ISIG coalesces simultaneous Ctrl-C signals
os.write(fd, b"\x03")
pump(2)
marks["teardown"] = b"\x1b[?1049l" in buf
try:
    os.kill(pid, signal.SIGKILL)
except ProcessLookupError:
    pass
os.waitpid(pid, 0)

for k, v in marks.items():
    print(f"  {k}: {'OK' if v else 'FAIL'}")
ok = all(marks.values())
print("MARKDOWN PTY SMOKE:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
