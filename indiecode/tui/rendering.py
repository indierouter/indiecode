"""Terminal capabilities, cell rendering, wrapping, markdown, and key input.

Self-contained stdlib UI primitives; no agent/session dependencies.
"""
import os
import re
import shutil
import sys
import unicodedata
from ..state import STATE, _env

try:
    import termios
    import tty
    import select as _select
    HAS_TUI = True
except ImportError:
    HAS_TUI = False

def _env(primary: str, legacy: str, default: str = "") -> str:
    return os.environ.get(primary, os.environ.get(legacy, default))

TUI_THEME = {
    "bg": "#0a0a0a", "raised": "#141414", "panel": "#111111", "chip": "#1c1c1c",
    "fg": "#ededed", "second": "#a1a1a1", "tert": "#6b6b6b", "thumb": "#2a2a2a",
    "accent": "#3291ff", "green": "#3ecf8e", "red": "#ff6166", "yellow": "#f5a623",
    "purple": "#b794f6",
}
RESET_ALL = "\x1b[0m"

# --- color capability detection ------------------------------------------
# Many terminals (bare TERM=xterm, linux console, old tmux/screen) don't
# support 24-bit color and MISPARSE `48;2;R;G;B` parameter-by-parameter —
# e.g. #2a2a2a = (42,42,42) contains 42 = green background, which then bleeds
# over the whole UI. Detect capability and fall back to 256/16-color codes.

def color_mode() -> str:
    if STATE._COLOR_MODE is not None:
        return STATE._COLOR_MODE
    if os.environ.get("NO_COLOR") is not None:
        STATE._COLOR_MODE = "none"
        return STATE._COLOR_MODE
    forced = _env("INDIECODE_COLOR", "HARNESS_COLOR", "").lower()
    if forced in ("truecolor", "256", "16", "none"):
        STATE._COLOR_MODE = forced
        return STATE._COLOR_MODE
    ct = os.environ.get("COLORTERM", "").lower()
    term = os.environ.get("TERM", "").lower()
    if ct in ("truecolor", "24bit") or "direct" in term:
        STATE._COLOR_MODE = "truecolor"
    elif any(k in term for k in ("256color", "tmux", "screen", "kitty",
                                 "wezterm", "alacritty", "ghostty", "xterm", "rxvt")):
        # 256-color SGR (38;5;n) is understood by every xterm-alike; safe default
        STATE._COLOR_MODE = "256"
    else:
        # linux console, vt100, unknown: basic 16 colors only
        STATE._COLOR_MODE = "16"
    return STATE._COLOR_MODE

def _palette_256():
    pal = [(0, 0, 0), (128, 0, 0), (0, 128, 0), (128, 128, 0),
           (0, 0, 128), (128, 0, 128), (0, 128, 128), (192, 192, 192),
           (128, 128, 128), (255, 0, 0), (0, 255, 0), (255, 255, 0),
           (0, 0, 255), (255, 0, 255), (0, 255, 255), (255, 255, 255)]
    levels = (0, 95, 135, 175, 215, 255)
    for r in levels:
        for g in levels:
            for b in levels:
                pal.append((r, g, b))
    for i in range(24):
        v = 8 + i * 10
        pal.append((v, v, v))
    return pal

_PAL256 = _palette_256()
_COLOR_IDX_CACHE: dict = {}

def _nearest_color(r, g, b, mode):
    key = (r, g, b, mode)
    idx = _COLOR_IDX_CACHE.get(key)
    if idx is None:
        pal = _PAL256 if mode == "256" else _PAL256[:16]
        idx = min(range(len(pal)),
                  key=lambda i: (pal[i][0] - r) ** 2 + (pal[i][1] - g) ** 2
                                + (pal[i][2] - b) ** 2)
        _COLOR_IDX_CACHE[key] = idx
    return idx

def _color_codes(hexstr, bg=False):
    """SGR params for a theme color at the terminal's capability level."""
    mode = color_mode()
    if mode == "none":
        return None
    r, g, b = _rgb(hexstr)
    if mode == "truecolor":
        return f"{48 if bg else 38};2;{r};{g};{b}"
    idx = _nearest_color(r, g, b, mode)
    if mode == "256":
        return f"{48 if bg else 38};5;{idx}"
    # 16-color: 30-37/90-97 fg, 40-47/100-107 bg
    base = (40 if bg else 30) if idx < 8 else (100 if bg else 90)
    return str(base + idx % 8)

def _rgb(hexstr):
    h = hexstr.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))

def _sgr(fg=None, bg=None, bold=False, dim=False, italic=False,
         underline=False, reverse=False):
    """Build a complete SGR sequence. Starts with a full reset so neither
    colors NOR attributes (bold/dim/...) leak from the previous style."""
    p = [RESET_ALL]
    f = _color_codes(fg or TUI_THEME["fg"])
    b = _color_codes(bg or TUI_THEME["bg"], bg=True)
    if f is not None:
        p.append(f"\x1b[{f}m")
    if b is not None:
        p.append(f"\x1b[{b}m")
    if bold: p.append("\x1b[1m")
    if dim: p.append("\x1b[2m")
    if italic: p.append("\x1b[3m")
    if underline: p.append("\x1b[4m")
    if reverse: p.append("\x1b[7m")
    return "".join(p)

def _ch_width(ch):
    """Terminal display width: East-Asian Wide/Fullwidth chars take 2 columns.
    Getting this wrong desyncs the cell grid from the real terminal — partial
    diff repaints land one column off and garbage accumulates (wide-char
    footer emoji was corrupting the input/stats bars)."""
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1

def _disp_width(s):
    return sum(_ch_width(c) for c in s)

def _trunc_disp(s: str, max_w: int) -> str:
    if max_w <= 0:
        return ""
    out, used = [], 0
    for ch in s:
        cw = _ch_width(ch)
        if used + cw > max_w:
            break
        out.append(ch)
        used += cw
    return "".join(out)

def _pad_disp(s: str, target_w: int) -> str:
    tr = _trunc_disp(s, target_w)
    pad = max(0, target_w - _disp_width(tr))
    return tr + (" " * pad)

class Frame:
    """Cell-grid frame buffer. Each cell is [char, style].

    Renders as a diff against the previous frame so only changed cells are
    written to the terminal — this is what keeps the UI flicker-free.
    """
    __slots__ = ("cols", "rows", "base", "cells", "_prev")

    def __init__(self, cols, rows):
        self.cols = cols
        self.rows = rows
        self.base = _sgr()
        self.cells = [[[" ", self.base] for _ in range(cols)] for _ in range(rows)]
        self._prev = None

    def clear(self):
        base = self.base
        self.cells = [[[" ", base] for _ in range(self.cols)] for _ in range(self.rows)]

    def set(self, x, y, ch, style):
        if 0 <= x < self.cols and 0 <= y < self.rows:
            self.cells[y][x] = [ch, style]

    def text(self, x, y, s, style):
        """Draw a string at (x, y), clipped at the right edge. Wide chars
        (CJK/emoji) occupy two cells: the char plus a '' continuation marker
        that the renderers skip. Returns next x."""
        cx = x
        for ch in s:
            # Strip Unicode Cf format chars (bidi overrides like U+202E,
            # zero-width chars) so untrusted strings cannot spoof terminal text.
            category = unicodedata.category(ch)
            if category == "Cf":
                continue
            # Defensive: never write control characters (e.g. leaked ESC
            # bytes) into cells — the diff renderer would emit them raw and
            # the terminal would interpret them as escape sequences,
            # corrupting the display state. Replace with a space.
            if category in ("Cc", "Cs"):
                ch = " "
            w = _ch_width(ch)
            if cx + w > self.cols:
                break  # never draw half a wide char at the edge
            if 0 <= cx and 0 <= y < self.rows:
                self.cells[y][cx] = [ch, style]
                if w == 2 and cx + 1 < self.cols:
                    self.cells[y][cx + 1] = ["", style]
            cx += w
        return cx

    def fill(self, x, y, w, h, style):
        for dy in range(h):
            for dx in range(w):
                self.set(x + dx, y + dy, " ", style)

    def _full_render(self):
        out = ["\x1b[H"]
        cur = None
        for y in range(self.rows):
            if y > 0:
                out.append("\r\n")
            row = self.cells[y]
            for x in range(self.cols):
                ch, st = row[x]
                if ch == "":
                    continue  # wide-char continuation cell
                if st != cur:
                    out.append(st)
                    cur = st
                out.append(ch)
        out.append(RESET_ALL)
        return "".join(out)

    def _diff_render(self):
        out = []
        for y in range(self.rows):
            row = self.cells[y]
            prev = self._prev[y]
            x = 0
            while x < self.cols:
                if row[x] != prev[x]:
                    run_start = x
                    while x < self.cols and row[x] != prev[x]:
                        x += 1
                    out.append(f"\x1b[{y + 1};{run_start + 1}H")
                    cur = None
                    for cx in range(run_start, x):
                        ch, st = row[cx]
                        if ch == "":
                            continue  # wide-char continuation cell
                        if st != cur:
                            out.append(st)
                            cur = st
                        out.append(ch)
                else:
                    x += 1
        if out:
            out.append(RESET_ALL)
        return "".join(out)

    def render(self):
        """Return the ANSI needed to update the screen. Diffs against the
        previous frame so only changed cells are emitted (flicker-free)."""
        if self._prev is None:
            result = self._full_render()
        else:
            result = self._diff_render()
        self._prev = [row[:] for row in self.cells]
        return result

class Terminal:
    """Owns raw-mode setup/teardown and the alternate screen buffer."""

    def __init__(self):
        self.fd = sys.stdin.fileno()
        self.old = None

    def setup(self):
        self.old = termios.tcgetattr(self.fd)
        tty.setraw(self.fd)  # no echo/icanon/isig/ixon/opost; VMIN=1 VTIME=0
        # re-enable ISIG so Ctrl-C still raises KeyboardInterrupt (safety net)
        new = termios.tcgetattr(self.fd)
        new[3] |= termios.ISIG
        termios.tcsetattr(self.fd, termios.TCSANOW, new)
        # set the theme background BEFORE clearing so the alt screen starts
        # painted with our bg, not whatever color the shell happened to have.
        # ?7l disables autowrap: an overflowing row must NEVER scroll the
        # screen (that desyncs the whole frame model — broken bars).
        # ?1007h enables Alternate Scroll Mode: mouse clicks & drags select
        # text natively in the terminal while mouse wheel still scrolls.
        sys.stdout.write("\x1b[?1049h\x1b[?7l\x1b[?1007h\x1b[?2004h"
                         + _sgr() + "\x1b[2J\x1b[H\x1b[?25l")
        sys.stdout.flush()

    def teardown(self):
        # full reset BEFORE leaving the alt screen so no bg/attrs bleed back
        # into the user's shell; restore autowrap
        sys.stdout.write(RESET_ALL + "\x1b[?25h\x1b[?7h\x1b[?2004l\x1b[?1007l\x1b[?1006l\x1b[?1000l\x1b[?1049l")
        sys.stdout.flush()
        if self.old is not None:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)

    def size(self):
        # query the tty directly: COLUMNS/LINES env vars may be stale/set by
        # a parent process and would leave parts of the screen unpainted.
        # NB: ioctls can succeed with 0x0 (fresh ptys) — guard against it.
        try:
            s = os.get_terminal_size(sys.stdout.fileno())
            if s.columns > 0 and s.lines > 0:
                return s
        except OSError:
            pass
        return shutil.get_terminal_size((80, 24))

def _wrap_line(s, width):
    """Word-wrap a single line to `width`, preserving leading indentation
    (on the first AND continuation lines). Returns a list of lines."""
    if width <= 0:
        return [s]
    if not s:
        return [""]
    indent = s[:len(s) - len(s.lstrip(" "))]
    if len(indent) >= width:
        indent = indent[:max(0, width - 1)]
    body = s.lstrip(" ")
    avail = max(1, width - len(indent))
    words = body.split(" ")
    lines, cur = [], ""
    for w in words:
        while _disp_width(w) > avail:  # very long word: hard-split by width
            if cur:
                lines.append(cur)
                cur = ""
            take, tw = "", 0
            for ch in w:
                cw = _ch_width(ch)
                if tw + cw > avail:
                    break
                take += ch
                tw += cw
            lines.append(take)
            w = w[len(take):]
        if cur:
            if _disp_width(cur) + 1 + _disp_width(w) <= avail:
                cur += " " + w
            else:
                lines.append(cur)
                cur = w
        else:
            cur = w
    if cur:
        lines.append(cur)
    return [indent + ln for ln in lines] or [indent or ""]

def wrap_text(s, width):
    """Wrap multi-line text to `width`. Returns a list of lines."""
    lines = []
    for para in s.split("\n"):
        lines.extend(_wrap_line(para, width))
    return lines

# --- lightweight markdown rendering (TUI) ------------------------------------
# stdlib-only, no markdown library: renders the subset models actually emit —
# # headings, **bold**, *italic*, `code`, ``` fences, - bullets, 1. lists,
# > quotes, --- rules, [links](url) — as styled cell segments. Unrecognized
# input passes through unchanged, and only PAIRED inline markers are consumed
# (a streaming half-typed ** stays literal until it closes).

_MD_HR = re.compile(r"^(?:-{3,}|\*{3,}|_{3,})$")
_MD_NUM = re.compile(r"^(\d{1,3})[.)]\s+(.*)$")
_MD_BULLET = re.compile(r"^[-*+]\s+(.*)$")
_MD_DETECT = re.compile(
    r"^#{1,6}\s"                  # heading
    r"|^\s*```"                  # fence
    r"|^\s*~~~"
    r"|^\s*[-*+]\s"              # bullet
    r"|^\s*\d+[.)]\s"            # numbered
    r"|^>"                        # quote
    r"|^\s*(?:-{3,}|\*{3,}|_{3,})\s*$"  # rule
    r"|\*\*"                     # bold
    r"|__"
    r"|\[[^\]]+\]\("            # link
    r"|^\s*\|[^\n]*\n\s*\|?\s*:?-+"  # table: header + delimiter
    r"|^\s*\|[^\n]*\n\s*\|",  # lenient: two | -led rows
    re.MULTILINE)

def _has_markdown(text: str) -> bool:
    return bool(_MD_DETECT.search(text or ""))

def _md_inline(s: str, bold=False, italic=False) -> list:
    """Inline markdown -> [(text, kind)] where kind is plain|bold|italic|
    bolditalic|code|link|linkurl. Only paired markers are consumed; marker
    boundaries are checked so snake_case / __init__ never false-positive."""
    out, buf, i, n = [], "", 0, len(s)
    def base():
        return ("bolditalic" if bold and italic else "bold" if bold
                else "italic" if italic else "plain")
    def flush():
        nonlocal buf
        if buf:
            out.append((buf, base()))
            buf = ""
    def boundaries_ok(j, mklen):
        # closing marker must be followed by a boundary (space/punct/end);
        # the OPENING side is deliberately unchecked for asterisks — models
        # often emit "word**bold**", and intraword false-positives for ** are
        # rare (underscores are protected separately by the multi-word rule)
        after = j + mklen >= n or s[j + mklen] in " \t.,;:!?)'\"-"
        return after
    while i < n:
        mk3 = s[i:i + 3]
        if not bold and mk3 in ("***", "___"):
            j = s.find(mk3, i + 3)
            if (j != -1 and boundaries_ok(j, 3)
                    and (mk3 == "***" or " " in s[i + 3:j])):  # ___: multi-word only
                flush()
                out.extend(_md_inline(s[i + 3:j], True, True))
                i = j + 3
                continue
        mk2 = s[i:i + 2]
        if not bold and mk2 in ("**", "__"):
            j = s.find(mk2, i + 2)
            if (j != -1 and boundaries_ok(j, 2)
                    and (mk2 == "**" or " " in s[i + 2:j])):   # __: multi-word only
                flush()
                out.extend(_md_inline(s[i + 2:j], True, italic))
                i = j + 2
                continue
        if s[i] in "*_" and not bold and not italic:
            j = s.find(s[i], i + 1)
            if (j != -1 and boundaries_ok(j, 1)
                    and s[i + 1:i + 2] not in ("", " ")
                    and s[j - 1:j] != " "
                    and (s[i] == "*" or " " in s[i + 1:j])):   # _: multi-word only
                flush()
                out.extend(_md_inline(s[i + 1:j], bold, True))
                i = j + 1
                continue
        if s[i] == "`":
            j = s.find("`", i + 1)
            if j != -1:
                flush()
                out.append((" " + s[i + 1:j] + " ", "code"))
                i = j + 1
                continue
        if s[i] == "[":
            j = s.find("](", i + 1)
            if j != -1:
                k = s.find(")", j + 2)
                if k != -1:
                    flush()
                    out.append((s[i + 1:j], "link"))
                    out.append((s[j + 2:k], "linkurl"))
                    i = k + 1
                    continue
        buf += s[i]
        i += 1
    flush()
    return out

def _md_wrap_segments(segs: list, width: int, indent: str = "",
                       lead=None) -> list:
    """Word-wrap styled segments to width, mirroring _wrap_line (leading
    indent kept on first AND continuation lines). `lead` tokens replace the
    indent on the first output line (bullet / quote bar / list number)."""
    segs = [(t, k) for t, k in segs if t]
    plain = "".join(t for t, _ in segs)
    if not plain.strip():
        return [[]]
    if segs and segs[0][0].startswith(" "):
        t0 = segs[0][0]
        indent += t0[:len(t0) - len(t0.lstrip(" "))]
        segs[0] = (t0.lstrip(" "), segs[0][1])
    words = []
    for t, k in segs:
        for w in t.split(" "):
            if w:
                words.append((w, k))
    if not words:
        return [[]]
    avail = max(1, width - len(indent))
    lines, cur, curw = [], [], 0
    for w, k in words:
        ww = _disp_width(w)
        while ww > avail:  # hard-split very long words (urls, hashes)
            piece, pw = "", 0
            for ch in w:
                cw = _ch_width(ch)
                if pw + cw > avail:
                    break
                piece += ch
                pw += cw
            if cur:
                lines.append(cur)
                cur, curw = [], 0
            lines.append([(indent + piece, k)])
            w = w[len(piece):]
            ww = _disp_width(w)
        if cur and curw + (0 if (cur[-1][0].endswith(" ")
                               or w[:1] in ".,;:!?)'\"") else 1) + ww > avail:
            lines.append(cur)
            cur, curw = [], 0
        if not cur:
            if not lines and lead:
                cur = list(lead)
            elif indent:
                cur = [(indent, "plain")]
            else:
                cur = []
            curw = _disp_width(cur[0][0]) if cur else 0
        prev = cur[-1][0] if cur else ""
        if prev and not prev.endswith(" ") and w[:1] not in ".,;:!?)'\"":
            cur.append((" " + w, k))
            curw += 1 + ww
        else:
            cur.append((w, k))
            curw += ww
    if cur:
        lines.append(cur)
    return lines

def _md_emit_code(code: list, width: int, out: list):
    """Fenced code block: each line padded to full width on the panel bg
    (hard-chopped by display width so wide chars can't desync the grid)."""
    if not code:
        out.append([])
        return
    pad = max(0, width - 2)
    for cl in code:
        disp = _disp_width(cl)
        if disp > pad:
            piece, pw = "", 0
            for ch in cl:
                cw = _ch_width(ch)
                if pw + cw > pad:
                    break
                piece += ch
                pw += cw
            cl, disp = piece, pw
        out.append([(" " + cl + " " * (pad - disp) + " ", "codeblock")])
    out.append([])

_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}.*\|.*$")

def _md_table_cells(line):
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [c.strip().replace("\\|", "|") for c in line.split("|")]

def _md_emit_lenient_table(rows, width, out):
    """rows: cell-lists (row 0 = header) -> box-drawing grid as kind segments.
    Columns shrink to fit, cells wrap, wide-char aware. Plain-pipe fallback
    when too narrow for a grid."""
    ncols = max(len(r) for r in rows)
    rows = [r + [""] * (ncols - len(r)) for r in rows]
    overhead = 3 * ncols + 1
    avail = width - overhead
    if avail < ncols * 3:
        for r in rows:
            out.append([(" | ".join(r), "plain")])
        return
    parsed = [[_md_inline(c) for c in row] for row in rows]
    segw = lambda segs: sum(_disp_width(t) for t, _ in segs)
    widths = [max(3, max(segw(row[i]) for row in parsed)) for i in range(ncols)]
    while sum(widths) > avail:  # shrink the widest column
        widths[widths.index(max(widths))] -= 1
    def hline(left, mid, right):
        out.append([(left + mid.join("─" * (w + 2) for w in widths) + right,
                     "tblborder")])
    hline("┌", "┬", "┐")
    for ri, row in enumerate(parsed):
        cell_lines = [_md_wrap_segments(c, widths[i]) for i, c in enumerate(row)]
        height = max(len(cl) for cl in cell_lines)
        for k in range(height):
            segs = [("│", "tblborder"), (" ", "plain")]
            for i in range(ncols):
                if i:
                    segs.append((" ", "plain"))
                ln = cell_lines[i][k] if k < len(cell_lines[i]) else []
                used = 0
                for text, kind in ln:
                    kk = ("tblhead" if kind != "code" else "code") if ri == 0 else kind
                    segs.append((text, kk))
                    used += _disp_width(text)
                segs.append((" " * (widths[i] - used + 1), "plain"))
                segs.append(("│", "tblborder"))
            out.append(segs)
        if ri == 0:
            hline("├", "┼", "┤")
    hline("└", "┴", "┘")

_MD_DELIM_CELL = re.compile(r"^\s*:?-{1,}:?\s*$")

def _md_split_row(line: str) -> list:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]

def _md_is_delim(line: str) -> bool:
    cells = _md_split_row(line)
    if not cells or not any("-" in c for c in cells):
        return False
    return all(_MD_DELIM_CELL.match(c) for c in cells if c)

def _md_parse_table(src: list, i: int):
    """Pipe table at src[i]: header row, src[i+1] delimiter row (---/:---/---:),
    then body rows while they start with '|'. Returns (rows, aligns, next_i)
    or (None, None, i) when src[i+1] is not a valid delimiter."""
    if i + 1 >= len(src) or not _md_is_delim(src[i + 1]):
        return None, None, i
    rows = [_md_split_row(src[i])]
    aligns = []
    for c in _md_split_row(src[i + 1]):
        left = c.startswith(":")
        right = c.endswith(":") and "-" in c
        aligns.append("center" if left and right else "right" if right else "left")
    j = i + 2
    while j < len(src) and src[j].lstrip().startswith("|"):
        rows.append(_md_split_row(src[j]))
        j += 1
    n = max(len(r) for r in rows)
    for r in rows:
        r.extend([""] * (n - len(r)))
    aligns.extend(["left"] * (n - len(aligns)))
    return rows, aligns, j

def _md_chop(text: str, limit: int) -> str:
    piece, pw = "", 0
    for ch in text:
        cw = _ch_width(ch)
        if pw + cw > limit:
            break
        piece += ch
        pw += cw
    return piece

def _md_emit_table(rows: list, aligns: list, width: int, out: list):
    """Render a table: borders + header in the theme's dim bar color, header
    cells bold, body cells plain (inline markdown styled), alignment from the
    delimiter colons. Columns shrink (widest first) to fit the width; cell
    content is hard-chopped by display width (wide-char safe)."""
    ncols = len(rows[0])
    if width < 3 * ncols + 1:
        _md_emit_lenient_table(rows, width, out)
        return
    colw = [max(_disp_width(r[c]) for r in rows) for c in range(ncols)]
    total = sum(colw) + 2 * ncols + ncols + 1
    if total > width:  # shrink the widest columns first, floor at 1
        excess = total - width
        while excess > 0:
            cands = [c for c in range(ncols) if colw[c] > 1]
            if not cands:
                break
            c = max(cands, key=lambda x: colw[x])
            colw[c] -= 1
            excess -= 1
    if sum(colw) + 3 * ncols + 1 > width:
        _md_emit_lenient_table(rows, width, out)
        return

    def emit_row(r, header):
        segs = [("│", "tablebar")]
        for c in range(ncols):
            isegs = _md_inline(r[c])
            plain = "".join(t for t, _ in isegs)
            if _disp_width(plain) > colw[c]:
                plain = _md_chop(plain, colw[c])
                isegs = [(plain, "plain")]
            fill = colw[c] - _disp_width(plain)
            a = aligns[c]
            if a == "right":
                lp, rp = fill, 0
            elif a == "center":
                lp, rp = fill // 2, fill - fill // 2
            else:
                lp, rp = 0, fill
            segs.append((" " * (lp + 1), "plain"))
            if header:
                segs.extend((t, "h3") if k == "plain" else (t, k)
                            for t, k in isegs)
            else:
                segs.extend(isegs)
            segs.append((" " * (rp + 1), "plain"))
            segs.append(("│", "tablebar"))
        out.append(segs)

    out.append([("┌" + "┬".join("─" * (colw[c] + 2)
                                 for c in range(ncols)) + "┐", "tablebar")])
    emit_row(rows[0], header=True)
    out.append([("├" + "┼".join("─" * (colw[c] + 2)
                                 for c in range(ncols)) + "┤", "tablebar")])
    for r in rows[1:]:
        emit_row(r, header=False)
    out.append([("└" + "┴".join("─" * (colw[c] + 2)
                                 for c in range(ncols)) + "┘", "tablebar")])

def render_markdown(text: str, width: int) -> list:
    """Styled-tuple view of markdown_lines (same output _block_lines renders).
    Kept for tests and any non-TUI consumer."""
    fg = _sgr(fg=TUI_THEME["fg"])
    return [[(t, _md_style(k) or fg) for t, k in ln]
            for ln in markdown_lines(text, width)]

def markdown_lines(text: str, width: int) -> list:
    """Block-level markdown -> list of lines, each a list of (text, kind)
    segments (kinds mapped to SGR styles by _md_style at render time)."""
    out = []
    src = text.split("\n")
    i, in_fence, fence, code = 0, False, "```", []
    while i < len(src):
        ln = src[i]
        stripped = ln.lstrip()
        if not in_fence and stripped.startswith(("```", "~~~")):
            in_fence, fence, code = True, stripped[:3], []
            i += 1
            continue
        if in_fence:
            if stripped == fence:
                in_fence = False
                _md_emit_code(code, width, out)
            else:
                code.append(ln)
            i += 1
            continue
        if _MD_HR.match(stripped):
            out.append([("─" * width, "hr")])
        elif stripped.startswith("|"):
            rows, aligns, j = _md_parse_table(src, i)
            if rows is not None:
                _md_emit_table(rows, aligns, width, out)
                i = j
                continue
            if i + 1 < len(src) and src[i + 1].strip().startswith("|"):
                # Lenient fallback for LLMs that omit GFM's delimiter row.
                rows = [_md_table_cells(ln)]
                i += 1
                while i < len(src) and src[i].strip().startswith("|"):
                    rows.append(_md_table_cells(src[i]))
                    i += 1
                _md_emit_lenient_table(rows, width, out)
                continue
            out.extend(_md_wrap_segments(_md_inline(ln), width))
        elif stripped.startswith("#"):
            m = re.match(r"^(#{1,6})\s+(.*)$", stripped)
            if m:
                kind = "h1" if len(m.group(1)) <= 2 else "h3"
                segs = [(t, k if k == "code" else kind)
                        for t, k in _md_inline(m.group(2))]
                out.extend(_md_wrap_segments(segs, width))
                out.append([])
            else:
                out.extend(_md_wrap_segments(_md_inline(ln), width))
        elif stripped.startswith(">"):
            inner = stripped.lstrip(">").strip()
            segs = [(t, "quote" if k == "plain" else k)
                    for t, k in _md_inline(inner)]
            out.extend(_md_wrap_segments(segs, width, indent="  ",
                                         lead=[("▎ ", "quotebar")]))
        elif _MD_BULLET.match(stripped):
            segs = _md_inline(_MD_BULLET.match(stripped).group(1))
            out.extend(_md_wrap_segments(segs, width, indent="  ",
                                         lead=[("• ", "bullet")]))
        else:
            m = _MD_NUM.match(stripped)
            if m:
                num = m.group(1)
                segs = _md_inline(m.group(2))
                out.extend(_md_wrap_segments(
                    segs, width, indent=" " * (len(num) + 2),
                    lead=[(num + ". ", "num")]))
            else:
                out.extend(_md_wrap_segments(_md_inline(ln), width))
        i += 1
    if in_fence:  # streaming: unclosed fence renders what we have
        _md_emit_code(code, width, out)
    return out

def _md_style(kind: str):
    """Map a markdown segment kind to a full SGR style."""
    T = TUI_THEME
    return {
        "plain": None,
        "bold": _sgr(bold=True),
        "italic": _sgr(italic=True),
        "bolditalic": _sgr(bold=True, italic=True),
        "code": _sgr(fg=T["fg"], bg=T["chip"]),
        "codeblock": _sgr(fg=T["fg"], bg=T["panel"]),
        "link": _sgr(fg=T["accent"], underline=True),
        "linkurl": _sgr(fg=T["tert"]),
        "h1": _sgr(fg=T["accent"], bold=True),
        "h3": _sgr(bold=True),
        "quote": _sgr(fg=T["second"]),
        "quotebar": _sgr(fg=T["thumb"]),
        "bullet": _sgr(fg=T["accent"]),
        "num": _sgr(fg=T["accent"]),
        "hr": _sgr(fg=T["thumb"]),
        "tblborder": _sgr(fg=T["thumb"]),
        "tblhead": _sgr(bold=True),
        "tablebar": _sgr(fg=T["thumb"]),
    }.get(kind)

# --- key reading (raw mode) -------------------------------------------------

def _read_byte(timeout):
    r, _, _ = _select.select([sys.stdin.fileno()], [], [], timeout)
    if not r:
        return None
    return os.read(sys.stdin.fileno(), 1)

def read_key(timeout=0.05):
    """Read one key. Returns tuples like ('char','a'), ('enter',), ('up',),
    ('backspace',), ('ctrl','c'), ('escape',) — or None on timeout."""
    b = _read_byte(timeout)
    if b is None:
        return None
    if b == b"\x1b":
        b2 = _read_byte(0.02)
        if b2 is None:
            return ("escape",)
        if b2 == b"[":
            b3 = _read_byte(0.02)
            if b3 is None:
                return ("escape",)
            if b3.isdigit() or b3 == b";":
                # CSI parameter sequence (e.g. \x1b[5~ PageUp): consume
                # through the final byte so it never leaks into the input
                params = b3
                while True:
                    nb = _read_byte(0.02)
                    if nb is None:
                        return ("other", params)
                    params += nb
                    if 0x40 <= nb[0] <= 0x7E:  # CSI final byte
                        break
                if params == b"200~":  # bracketed paste: read through ESC[201~
                    payload = bytearray()
                    marker = b"\x1b[201~"
                    while len(payload) < 1024 * 1024:
                        nb = _read_byte(0.2)
                        if nb is None:
                            break
                        payload.extend(nb)
                        if payload.endswith(marker):
                            del payload[-len(marker):]
                            break
                    return ("paste", payload.decode("utf-8", "replace"))
                if params.endswith(b"~"):
                    num = params[:-1].split(b";")[0]
                    return {b"1": ("home",), b"7": ("home",),
                            b"4": ("end",), b"8": ("end",),
                            b"3": ("delete",), b"5": ("pageup",),
                            b"6": ("pagedown",)}.get(num, ("other", params))
                return ("other", params)
            if b3 == b"<":
                # SGR mouse (mode 1006): \x1b[<btn;col;row M/m. Wheel events
                # scroll; clicks are consumed silently so they never leak
                # into the input line as literal text.
                params = b""
                while True:
                    nb = _read_byte(0.02)
                    if nb is None:
                        return ("other", params)
                    params += nb
                    if nb in (b"M", b"m"):
                        break
                try:
                    btn = int(params[:-1].split(b";")[0])
                except (ValueError, IndexError):
                    return ("other", params)
                if btn == 64:
                    return ("wheel", "up")
                if btn == 65:
                    return ("wheel", "down")
                return ("other", params)
            if b3 == b"M":
                # X10 mouse fallback (pre-1006 terminals): 3 raw bytes follow
                # \x1b[M — consume them all so nothing leaks into input
                b0 = _read_byte(0.02)
                _read_byte(0.02)
                _read_byte(0.02)
                if b0 is not None:
                    btn = b0[0] - 32
                    if btn == 64:
                        return ("wheel", "up")
                    if btn == 65:
                        return ("wheel", "down")
                return ("other", b"M")
            return {b"A": ("up",), b"B": ("down",), b"C": ("right",),
                    b"D": ("left",), b"H": ("home",), b"F": ("end",),
                    b"Z": ("shift_tab",)}.get(
                        b3, ("csi", b3))
        if b2 == b"O":
            b3 = _read_byte(0.02)
            return {b"A": ("up",), b"B": ("down",), b"C": ("right",),
                    b"D": ("left",)}.get(b3, ("other", b"\x1bO" + b3))
        if b2 == b"\x1b":
            return ("escape",)
        return ("alt", b2)
    if b in (b"\r", b"\n"):
        return ("enter",)
    if b in (b"\x7f", b"\x08"):
        return ("backspace",)
    if b == b"\t":
        return ("tab",)
    if b == b"\x03":
        return ("ctrl", "c")
    if b == b"\x04":
        return ("ctrl", "d")
    if b == b"\x01":
        return ("ctrl", "a")
    if b == b"\x05":
        return ("ctrl", "e")
    if b == b"\x17":
        return ("ctrl", "w")
    if b == b"\x15":
        return ("ctrl", "u")
    if b == b"\x0c":
        return ("ctrl", "l")
    if b == b"\x10":
        return ("ctrl", "p")
    if b == b"\x0b":
        return ("ctrl", "k")
    if b == b"\x06":
        return ("ctrl", "f")
    if b == b"\x14":
        return ("ctrl", "t")
    if b == b"\x12":
        return ("ctrl", "r")
    if b == b"\x0e":
        return ("ctrl", "n")
    if b == b"\x07":
        return ("ctrl", "g")
    if b == b"\x0f":
        return ("ctrl", "o")
    if b == b"\x16":
        return ("ctrl", "v")
    if b[0] >= 0x80:  # start of a UTF-8 multi-byte sequence
        n = 4 if b[0] >= 0xF0 else 3 if b[0] >= 0xE0 else 2
        seq = b
        while len(seq) < n:
            nb = _read_byte(0.02)
            if nb is None:
                break
            seq += nb
        try:
            return ("char", seq.decode("utf-8"))
        except UnicodeDecodeError:
            return ("other", seq)
    if b >= b" ":
        return ("char", b.decode("utf-8", "replace"))
    return ("other", b)



SPINNER = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]


# Re-export private rendering helpers too: the agent controller intentionally
# shares these primitives (Python's default import-* hides underscore names).
__all__ = [n for n in globals()
           if not n.startswith("__") and n not in {"os", "re", "sys", "unicodedata", "_select", "termios", "tty"}]
