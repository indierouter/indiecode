#!/usr/bin/env python3
"""Pty test: dangerous command -> confirm overlay -> 'a' (always allow) ->
rule persisted to permissions.json -> /perms shows it. Isolated HOME."""
import os, pty, select, sys, time, signal, struct, fcntl, termios, tempfile, json
from pathlib import Path

home = tempfile.mkdtemp(prefix="harness-perms-test-")
HARNESS = os.environ.get("HARNESS_PY", str(Path(__file__).resolve().parent.parent / "harness.py"))
env = dict(os.environ, TERM="xterm-256color", HOME=home,
           HARNESS_MODEL=os.environ.get("HARNESS_MODEL", "qwen4-35b-a3b-iq8r"))
pid, fd = pty.fork()
if pid == 0:
    os.chdir("/tmp")
    os.execvpe("python3", ["python3", HARNESS], env)
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
os.set_blocking(fd, False)
buf = b""

def pump(sec):
    global buf
    t0 = time.time()
    while time.time() - t0 < sec:
        r, _, _ = select.select([fd], [], [], 0.1)
        if r:
            try:
                d = os.read(fd, 65536)
            except OSError:
                return
            if not d:
                return
            buf += d

def wait_for(marker, timeout=60):
    t0 = time.time()
    while marker not in buf and time.time() - t0 < timeout:
        pump(0.3)
    return marker in buf

pump(3)
# a dangerous-pattern command that is harmless if executed (sudo -n fails fast)
os.write(fd, b"Run bash exactly: sudo -n echo perms-ok. Report the tool result verbatim.\r")
got_overlay = wait_for(b"[a]lways", 90)
marks = {"overlay_with_always": got_overlay}
if got_overlay:
    os.write(fd, b"a")  # always allow
    # Trigger a complete frame so unchanged spaces cannot fragment the message.
    pump(0.8)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    os.write(fd, b"\x1b[<65;1;1M")
    marks["rule_saved"] = wait_for(b"allow rule saved", 6)
# wait for the turn to finish, then /perms
pump(5)
os.write(fd, b"/perms\r")
pump(2)
# The diff renderer may split the rule across cursor moves. Check a full repaint.
mark = len(buf)
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 38, 120, 0, 0))
os.write(fd, b"\x1b[<65;1;1M")
pump(1)
marks["perms_shows_rule"] = b"Bash(sudo -n echo perms-ok)" in buf[mark:]
os.write(fd, b"/quit\r")
pump(1)
try:
    os.kill(pid, signal.SIGKILL)
except ProcessLookupError:
    pass
os.waitpid(pid, 0)
pf = os.path.join(home, ".indiecode", "permissions.json")
marks["persisted"] = (os.path.isfile(pf) and
                      "Bash(sudo -n echo perms-ok)" in json.load(open(pf)).get("allow", []))
ok = all(marks.values())
print("PERMS PTY:", "PASS" if ok else "FAIL", marks)
sys.exit(0 if ok else 1)
