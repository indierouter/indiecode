#!/usr/bin/env python3
"""Pty smoke: /model + /providers in the TUI. Verifies the model list is
auto-fetched from the live provider (/model bare), a @provider:model switch
takes effect (info line + an actual answer through the new endpoint)."""
import os, pty, select, signal, struct, fcntl, termios, time, sys
from pathlib import Path

HARNESS = os.environ.get("HARNESS_PY", str(Path(__file__).resolve().parent.parent / "harness.py"))
# hermetic home with a named provider pointing at the local server
import tempfile
HOME = tempfile.mkdtemp(prefix="harness-model-smoke-")
Path(HOME, "providers.json").write_text(
    '{"providers": {"self": {"base_url": "http://localhost:8013/v1", '
    '"api_key": "ollama", "default": true}}}')

env = dict(os.environ, HARNESS_HOME=HOME, HARNESS_MODEL="qwen4-35b-a3b-iq8r",
           TERM="xterm-256color")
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
# NB: bare /model and /providers open their value menus, and Enter ACCEPTS the
# menu selection — so dismiss the menu with Esc first. Esc must be its own
# write with a pause: Esc+Enter in one burst decodes as alt-enter.
def run_bare(line):
    os.write(fd, line.encode())
    pump(0.4)
    os.write(fd, b"\x1b")          # Esc: dismiss the value menu
    pump(0.4)
    os.write(fd, b"\r")            # Enter: run the bare command
    pump(2)

run_bare("/model")                 # status + auto-fetch the model list
# Read a full screen after asynchronous discovery to avoid fragmented cell updates.
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 38, 120, 0, 0))
os.write(fd, b"\x1b[<65;1;1M")
pump(0.5)
marks["model_status"] = b"active model" in buf
marks["models_fetched"] = b"@self:qwen4-35b-a3b-iq8r" in buf and b"ctx 262k" in buf
run_bare("/providers")             # provider table
marks["providers_listed"] = b"providers:" in buf and b"@self" in buf
os.write(fd, b"/model @self:qwen4-35b-a3b-iq8r\r")   # full ref: menu self-dismisses
pump(2)
# the diff renderer can split this info line at cells unchanged from a
# previous frame — force a FULL repaint (resize + no-op wheel key) and
# check the marker against the repaint segment only
mark = len(buf)
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 31, 100, 0, 0))
os.write(fd, b"\x1b[<65;1;1M")
pump(1.5)
marks["model_switched"] = b"model \xe2\x86\x92 @self:qwen4-35b-a3b-iq8r" in buf[mark:]
os.write(fd, b"What is 2+2? Answer in one word.\r")  # answer via the provider
for _ in range(60):
    pump(0.5)
    if b"Four" in buf:
        pump(0.5)
        break
marks["answered"] = b"Four" in buf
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
print("MODEL PTY SMOKE:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
