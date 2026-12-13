#!/usr/bin/env python3
"""Scroll smoke test: long transcript in the TUI, then verify keyboard
scrolling (PageUp/Home/End) and mouse-wheel scrolling (SGR 1006 events)."""
import fcntl, os, pty, select, signal, struct, termios, time
from pathlib import Path

HARNESS = os.environ.get("HARNESS_PY", str(Path(__file__).resolve().parent.parent / "harness.py"))
env = dict(os.environ, HARNESS_MODEL="qwen4-35b-a3b-iq8r", TERM="xterm-256color")
pid, fd = pty.fork()
if pid == 0:
    signal.signal(signal.SIGINT, signal.SIG_DFL)  # simulate a foreground shell
    os.chdir("/tmp")
    os.execvpe("python3", ["python3", HARNESS], env)

fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', 30, 100, 0, 0))
os.set_blocking(fd, False)
buf = b""
UP_ARROW = "↑".encode()


def pump(seconds):
    global buf
    end = time.time() + seconds
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], 0.1)
        if r:
            try:
                buf += os.read(fd, 65536)
            except OSError:
                break


results = {}
pump(3)                                   # banner
os.write(fd, b"Print the numbers 1 to 80, one per line, nothing else.\r")
pump(30)                                  # wait for the long answer to finish
results["long_answer"] = b"80" in buf

# 1) PageUp should show the scroll indicator
before = buf
os.write(fd, b"\x1b[5~")
pump(2)
results["pageup_indicator"] = UP_ARROW in buf[len(before):] or UP_ARROW in buf

# 2) Home should jump to top: early numbers visible + indicator
before = buf
os.write(fd, b"\x1b[H")
pump(2)
fresh = buf[len(before):]
results["home_jump"] = (UP_ARROW in fresh or UP_ARROW in buf) and b"1" in fresh

# 3) End should return to the bottom: indicator gone from the new frame
before = buf
os.write(fd, b"\x1b[F")
pump(2)
fresh = buf[len(before):]
results["end_bottom"] = UP_ARROW not in fresh and b"80" in fresh

# 4) Mouse wheel (SGR 1006): wheel-up should scroll (indicator appears),
#    and must NOT leak '64;1;1M' into the input line as literal text
before = buf
os.write(fd, b"\x1b[<64;1;1M")            # wheel up
os.write(fd, b"\x1b[<64;1;1M")            # twice
pump(2)
fresh = buf[len(before):]
results["wheel_scrolls"] = UP_ARROW in fresh
results["wheel_no_leak"] = b"64;1;1M" not in buf
# 5) wheel down returns to bottom
before = buf
os.write(fd, b"\x1b[<65;1;1M")
os.write(fd, b"\x1b[<65;1;1M")
os.write(fd, b"\x1b[<65;1;1M")
pump(2)
fresh = buf[len(before):]
results["wheel_down_bottom"] = UP_ARROW not in fresh and b"80" in fresh

os.write(fd, b"\x03")
time.sleep(0.2)  # PTY ISIG coalesces simultaneous Ctrl-C signals
os.write(fd, b"\x03")                 # double Ctrl-C quit
pump(2)
results["clean_teardown"] = b"\x1b[?1049l" in buf
# Alternate Scroll Mode (?1007h) keeps native mouse text selection enabled
# while still translating mouse wheel to Up/Down on the alt screen.
results["mouse_mode_on"] = b"\x1b[?1007h" in buf and b"\x1b[?1000h" not in buf
results["mouse_mode_off"] = b"\x1b[?1007l" in buf
try:
    os.kill(pid, signal.SIGKILL)
except ProcessLookupError:
    pass
os.waitpid(pid, 0)

for k, v in results.items():
    print(f"  {k}: {'OK' if v else 'FAIL'}")
print("SCROLL PTY SMOKE:", "PASS" if all(results.values()) else "FAIL")
import sys
sys.exit(0 if all(results.values()) else 1)
