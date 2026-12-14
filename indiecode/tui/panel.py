"""Scrollable search and status overlay for the interactive terminal."""
from .rendering import TUI_THEME, _sgr, _trunc_disp


class Panel:
    def __init__(self, kind, title, rows, query=""):
        self.kind = kind
        self.title = title
        self.rows = rows
        self.query = query[:256]
        self.index = 0

    def matches(self):
        terms = self.query.casefold().split()
        return [row for row in self.rows if all(term in f"{row[0]} {row[1]}".casefold() for term in terms)]

    def move(self, delta):
        count = len(self.matches())
        self.index = max(0, min(count - 1, self.index + delta))

    def selected(self):
        matches = self.matches()
        return matches[min(self.index, len(matches) - 1)][2] if matches else None

    def render(self, frame):
        width = max(1, min(frame.cols - 4, 84))
        height = max(1, min(frame.rows - 2, 19))
        left = (frame.cols - width) // 2
        top = (frame.rows - height) // 2
        normal = _sgr(fg=TUI_THEME["fg"], bg=TUI_THEME["raised"])
        secondary = _sgr(fg=TUI_THEME["second"], bg=TUI_THEME["raised"])
        title = _sgr(fg=TUI_THEME["accent"], bg=TUI_THEME["raised"], bold=True)
        highlight = _sgr(fg=TUI_THEME["bg"], bg=TUI_THEME["accent"], bold=True)
        frame.fill(left, top, width, height, normal)
        frame.text(left, top, _trunc_disp(f" {self.title}", width), title)
        if height < 5:
            return
        inner = max(1, width - 2)
        frame.text(left + 1, top + 1, _trunc_disp(f"Filter {self.query}▏", inner), secondary)
        rows = self.matches()
        window = height - 3
        start = max(0, min(self.index - window + 1, len(rows) - window))
        for offset, (label, description, _) in enumerate(rows[start:start + window]):
            y = top + 2 + offset
            selected = start + offset == self.index
            style = highlight if selected else normal
            frame.fill(left + 1, y, inner, 1, style)
            shown = f"{'›' if selected else ' '} {label}"
            if description:
                shown += f"  {description}"
            frame.text(left + 1, y, _trunc_disp(shown, inner), style)
        if not rows:
            frame.text(left + 1, top + 2, _trunc_disp("No matches", inner), secondary)
        suffix = " · Ctrl-R refresh" if self.kind in ("status", "context", "sessions", "files") else ""
        frame.text(left + 1, top + height - 1,
                   _trunc_disp(f"↑↓ navigate · Enter {'close' if self.kind in ('status', 'context') else 'select'}"
                               f" · Esc back{suffix}", inner), secondary)


def shortcuts(home):
    """Only bind unoccupied Alt-letter keys to existing read-only panels."""
    import json
    try:
        values = json.loads((home / "shortcuts.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    allowed = ("palette", "files", "history", "sessions", "context", "status")
    occupied = {"alt-p", "alt-n"}
    if not isinstance(values, dict):
        return {}
    return {("alt", key[4:].encode("ascii")): action for key, action in values.items()
            if isinstance(key, str) and len(key) == 5 and key.startswith("alt-")
            and "a" <= key[4] <= "z" and key not in occupied and action in allowed}


def split_diff(lines, width):
    """Pair adjacent remove/add runs within a hunk and preserve context on both sides."""
    from itertools import zip_longest
    from .rendering import _pad_disp

    plain = _sgr(fg=TUI_THEME["second"])
    removed = _sgr(fg=TUI_THEME["red"])
    added = _sgr(fg=TUI_THEME["green"])
    column = (width - 5) // 2
    rows = []

    def pair(left, right, changed):
        rows.append([("  " + _pad_disp(left, column), removed if changed else plain),
                     (" │ ", plain), (_trunc_disp(right, column), added if changed else plain)])

    pos = 0
    while pos < len(lines):
        line = lines[pos]
        if line.startswith(("--- ", "+++ ", "@@")):
            rows.append([(_trunc_disp("  " + line, width), _sgr(fg=TUI_THEME["accent"]))])
            pos += 1
        elif line.startswith(("-", "+")):
            start = pos
            while pos < len(lines) and lines[pos].startswith("-"):
                pos += 1
            middle = pos
            while pos < len(lines) and lines[pos].startswith("+"):
                pos += 1
            for left, right in zip_longest(lines[start:middle], lines[middle:pos], fillvalue=""):
                pair(left, right, True)
        else:
            pair(line, line, False)
            pos += 1
    return rows
