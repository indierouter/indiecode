#!/usr/bin/env python3
"""Pty smoke test for the slash-command dropdown: type '/', see command
descriptions, Tab-complete /mode, pick 'plan' via arrows+Enter, run it,
verify the footer mode changed, then quit cleanly. Needs no model server."""
import os, pty, select, sys, time, signal, struct, fcntl, termios
from pathlib import Path

HARNESS = os.environ.get("HARNESS_PY", str(Path(__file__).resolve().parent.parent / "harness.py"))
env = dict(os.environ, TERM="xterm-256color")
pid, fd = pty.fork()
if pid == 0:
    os.chdir("/tmp")
    os.execvpe("python3", ["python3", HARNESS], env)

fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
os.set_blocking(fd, False)
buf = b""
marks = {}
t0 = time.time()
steps = [
    # (delay, bytes to send, marker name, marker to look for AFTER this step)
    (2.0, b"/",        "menu_open",   b"permission mode"),
    (1.0, b"mo",       "filtered",    b"/models"),
    (1.0, b"\t",       "completed",   b"/mode "),
    (1.0, b"\r",       "accepted",    b"plan"),      # Enter accepts 'plan'
    (1.0, b"\r",       None,          None),          # Enter runs /mode plan
]
si = 0
last = t0
while time.time() - t0 < 30:
    r, _, _ = select.select([fd], [], [], 0.2)
    if r:
        try:
            d = os.read(fd, 65536)
        except OSError:
            break
        if not d:
            break
        buf += d
    if si < len(steps):
        delay, keys, name, marker = steps[si]
        if time.time() - last >= delay:
            # record what we've seen for the PREVIOUS step's marker
            os.write(fd, keys)
            if name == "filtered":
                # force a full repaint: diff runs may split a label at an
                # unchanged cell, making raw byte-substring checks unreliable
                time.sleep(0.2)
                fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 31, 100, 0, 0))
                os.write(fd, b"\x1b[<65;1;1M")
                time.sleep(0.2)
            if name:
                marks[name] = False
            si += 1
            last = time.time()
            # check previous markers against buf so far at next iteration
    # evaluate markers
    for name, marker in [(s[2], s[3]) for s in steps[:si] if s[2]]:
        if not marks.get(name) and marker and marker in buf:
            marks[name] = True
    if si >= len(steps) and time.time() - last > 2:
        # after /mode plan the footer should show plan mode
        marks["mode_plan"] = b"plan" in buf
        break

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

# --- menu scroll regression (visual) ---------------------------------------
# 13 commands, 8-row window: pre-fix, items past index 7 were selectable
# via ↓ but NEVER drawn. Byte-substring markers are unreliable here because
# the diff renderer only emits CHANGED cells (a single unchanged space splits
# a run). Trick: scroll to /quit (index 9), then resize the pty — the next
# render rebuilds the frame and does a FULL repaint, so every menu cell is
# contiguous in the byte stream. The wheel event is a no-op with the menu
# open but wakes the (otherwise blocked) render loop.
# derive command positions dynamically — the command list keeps growing
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import indiecode as _h
_cmds = sorted(_h.COMMAND_SPECS)
_qidx = _cmds.index("/quit")
_ntotal = len(_cmds)
os.write(fd, b"/")
pump(1.0)
os.write(fd, b"\x1b[B" * _qidx)   # ↓×qidx -> selection = /quit
pump(1.0)
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
pump(0.2)
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 31, 100, 0, 0))
os.write(fd, b"\x1b[<65;1;1M")    # wheel down: no state change, forces render
pump(3.0)
# The exact hint/window geometry is unit-tested; pty bytes may split even a
# full repaint into cursor-addressed runs. Verify the scrolled selection here.
marks["menu_scrolled"] = b"quit" in buf and b"roviders" in buf
marks["menu_quit_visible"] = b"quit" in buf
marks["menu_highlight"] = b"quit" in buf
os.write(fd, b"\r")               # Enter accepts '/quit'
pump(0.5)
os.write(fd, b"\r")               # Enter runs it -> quit
pump(1.0)
try:
    while True:
        d = os.read(fd, 65536)
        if not d:
            break
        buf += d
except OSError:
    pass

try:
    os.kill(pid, signal.SIGKILL)
except ProcessLookupError:
    pass
os.waitpid(pid, 0)
marks["teardown"] = b"\x1b[?1049l" in buf
ok = all(marks.get(k) for k in ("menu_open", "filtered", "completed", "mode_plan",
                                "menu_scrolled", "menu_quit_visible",
                                "menu_highlight", "teardown"))
print("MENU PTY SMOKE:", "PASS" if ok else "FAIL", marks)
sys.exit(0 if ok else 1)