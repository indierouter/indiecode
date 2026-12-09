#!/usr/bin/env python3
"""Replay TUI pty output into a cell grid to inspect what the screen
actually looks like after dropdown interactions."""
import os, pty, select, time, signal, struct, fcntl, termios, re, sys, unicodedata
from pathlib import Path

ROWS, COLS = 30, 100

class Screen:
    def __init__(self):
        self.cells = [[" "] * COLS for _ in range(ROWS)]
        self.styles = [[None] * COLS for _ in range(ROWS)]
        self.fg = self.bg = "def"
        self.attrs = set()
        self.r = self.c = 0
    def feed(self, data):
        text = data.decode("utf-8", "replace")
        i = 0
        while i < len(text):
            ch = text[i]
            if ch == "\x1b":
                m = re.match(r"\x1b\[([0-9;?]*)([@-~])", text[i:])
                if m:
                    params, final = m.group(1), m.group(2)
                    if final == "H":
                        p = params.split(";")
                        self.r = int(p[0]) - 1 if p[0] else 0
                        self.c = int(p[1]) - 1 if len(p) > 1 and p[1] else 0
                    elif final == "J" and params in ("2", ""):
                        self.cells = [[" "] * COLS for _ in range(ROWS)]
                        self.styles = [[(self.fg, self.bg, frozenset(self.attrs))] * COLS for _ in range(ROWS)]
                    elif final in ("l", "h") and params == "?7":
                        self.autowrap = (final == "h")
                    elif final == "m":
                        ps = [int(x) if x else 0 for x in params.split(";")] if params else [0]
                        k = 0
                        while k < len(ps):
                            v = ps[k]
                            if v == 0:
                                self.fg = self.bg = "def"; self.attrs = set()
                            elif v in (38, 48):
                                which = "fg" if v == 38 else "bg"
                                if k + 1 < len(ps) and ps[k+1] == 5:
                                    setattr(self, which, ps[k+2]); k += 2
                                elif k + 1 < len(ps) and ps[k+1] == 2:
                                    setattr(self, which, tuple(ps[k+2:k+5])); k += 4
                            elif v in (1, 2, 3, 4, 7):
                                self.attrs.add(v)
                            elif 30 <= v <= 37 or 90 <= v <= 97:
                                self.fg = v
                            elif 40 <= v <= 47 or 100 <= v <= 107:
                                self.bg = v
                            k += 1
                    i += m.end()
                    continue
                m = re.match(r"\x1b\][^\x07]*(\x07|\x1b\\)", text[i:])
                if m:
                    i += m.end(); continue
                i += 1
                continue
            if ch == "\r":
                self.c = 0
            elif ch == "\n":
                self.r = min(ROWS - 1, self.r + 1)
            elif ord(ch) >= 32:
                w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
                if 0 <= self.r < ROWS and 0 <= self.c < COLS:
                    self.cells[self.r][self.c] = ch
                    self.styles[self.r][self.c] = (self.fg, self.bg, frozenset(self.attrs))
                    if w == 2 and self.c + 1 < COLS:
                        self.cells[self.r][self.c + 1] = ""
                self.c += w
                if self.c >= COLS:
                    if getattr(self, "autowrap", True):
                        self.c = 0
                        self.r = min(ROWS - 1, self.r + 1)
                    else:
                        self.c = COLS - 1  # DECAWM off: cursor sticks at edge
            i += 1
    def dump(self, rows=None):
        rng = rows if rows is not None else range(ROWS)
        for r in rng:
            print(f"{r:2}|{''.join(self.cells[r]).rstrip()}")
            bgs = {}
            for c in range(COLS):
                st = self.styles[r][c]
                if st and self.cells[r][c] != " " or (st and st[1] not in ("def", 232, None)):
                    key = st
                    bgs.setdefault(key, []).append(c)
            interesting = {k: (v[0], v[-1]) for k, v in bgs.items() if k[1] not in (232, "def") or k[2]}
            if interesting:
                print(f"    styles: {interesting}")

HARNESS = os.environ.get("HARNESS_PY", str(Path(__file__).resolve().parent.parent / "harness.py"))
env = dict(os.environ, TERM="xterm-256color", HARNESS_MODEL="qwen4-35b-a3b-iq8r")
pid, fd = pty.fork()
if pid == 0:
    os.chdir("/tmp")
    os.execvpe("python3", ["python3", HARNESS], env)
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
os.set_blocking(fd, False)
scr = Screen()

def pump(sec):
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
            scr.feed(d)

def send(keys, label, settle=0.8, show=None):
    os.write(fd, keys)
    pump(settle)
    print(f"\n===== {label} =====")
    scr.dump(show if show is not None else range(ROWS - 12, ROWS))

pump(3.0)
os.write(fd, b"Reply with exactly this markdown and nothing else: a heading '## Demo', a line with **bold** and `code`, a table | Name | Qty | with rows | apple | 3 | and | banana | 12 |, and a python code fence containing print('hi')\r")
# wait for the table bottom border to render
t0 = time.time()
while time.time() - t0 < 90:
    pump(1.0)
    flat = "\n".join("".join(r) for r in scr.cells)
    if "\u2514" in flat and "print" in flat:
        break
flat = "\n".join("".join(r) for r in scr.cells)
marks = {
    "table_top": "\u250c" in flat and "\u252c" in flat,
    "table_bottom": "\u2514" in flat and "\u2534" in flat,
    "table_rows": "apple" in flat and "banana" in flat,
    "code_fence": "print('hi')" in flat,
    "heading": "Demo" in flat,
    "no_raw_bold_in_answer": "**bold**" not in flat.split("fence containing")[1],
}
ok = all(marks.values())
if not ok:
    scr.dump(range(0, ROWS))
print("MD PTY SMOKE:", "PASS" if ok else "FAIL", marks)
import sys as _sys
_exit = 0 if ok else 1
os.kill(pid, signal.SIGKILL)
os.waitpid(pid, 0)
import sys
sys.exit(_exit)
