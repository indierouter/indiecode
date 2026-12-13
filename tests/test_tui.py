#!/usr/bin/env python3
"""Fast, dependency-free regression tests for the my-harness TUI layer.

Run:  python3 tests/test_tui.py
(No model server or TTY required — exercises the frame buffer, event
processing, input handling, and command dispatch in isolation.)
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import indiecode as h


class MockSession:
    def __init__(self):
        self.messages = [{"role": "system", "content": "x"}]
        self.path = "/tmp/mock-session"

    def append(self, e):
        pass

    def close(self):
        pass


def test_wrap_text():
    assert h.wrap_text("hello world", 5) == ["hello", "world"]
    assert h.wrap_text("a\nbb", 10) == ["a", "bb"]
    assert h.wrap_text("supercalifragilistic", 5) == ["super", "calif", "ragil", "istic"]


def test_frame():
    f = h.Frame(10, 3)
    f.text(0, 0, "abc", h._sgr())
    assert f.cells[0][0][0] == "a" and f.cells[0][2][0] == "c"
    f.set(5, 1, "X", h._sgr(fg=h.TUI_THEME["accent"]))
    out = f.render()
    assert "abc" in out and "X" in out
    assert out.startswith("\x1b[H")


def test_event_processing():
    tui = h.TuiController(MockSession())
    tui.event_queue.put(("thinking_start", None))
    tui.drain_events()
    assert tui.transcript[-1]["type"] == "thinking"
    tui.event_queue.put(("content", "Hello "))
    tui.drain_events()
    assert tui.transcript[-1]["type"] == "assistant"
    assert tui.transcript[-1]["text"] == "Hello "
    tui.event_queue.put(("content", "world"))
    tui.drain_events()
    assert tui.transcript[-1]["text"] == "Hello world"
    tui.event_queue.put(("tool_call", "read", '{"path":"x"}'))
    tui.drain_events()
    assert tui.transcript[-1]["type"] == "tool" and tui.transcript[-1]["name"] == "read"
    tui.event_queue.put(("tool_result", "read", "file contents"))
    tui.drain_events()
    assert tui.transcript[-1]["done"] and tui.transcript[-1]["result"] == "file contents"
    tui.status["working"] = True
    tui.event_queue.put(("idle", None))
    tui.drain_events()
    assert tui.status["working"] is False


def test_parallel_tool_output_and_status_use_call_id():
    tui = h.TuiController(MockSession())
    for prefix, agent in (("", ()), ("subagent_", ("worker",))):
        call_event = "tool_call" if not agent else "subagent_tool"
        tui._process_event((call_event, *agent, "bash", "first command", "call-1"))
        tui._process_event((call_event, *agent, "bash", "second command", "call-2"))
        tui._process_event((prefix + "tool_output", *agent, "call-1", "\x1b[31mfirst\x1b[0m"))
        tui._process_event((prefix + "tool_result", *agent, "bash", "ignored", "unknown", False))
        view = tui.views[agent[0]] if agent else tui.transcript
        first, second = view[-2:]
        assert first["stream"] == "first" and second["stream"] == ""
        assert not first["done"] and not second["done"]
        tui._process_event((prefix + "tool_result", *agent, "bash", "[exit 1]", "call-1", False))
        tui._process_event((prefix + "tool_result", *agent, "bash", "ERROR: literal output", "call-2", True))
        assert first["result"] == "[exit 1]" and first["ok"] is False
        assert second["result"] == "ERROR: literal output" and second["ok"] is True
        assert "✗" in tui._block_lines(first, 60)[0][0][0]
        assert "✓" in tui._block_lines(second, 60)[0][0][0]


def test_hard_rewind_waits_for_confirmation_without_blocking_input():
    session = MockSession()
    refs = ["refs/checkpoints/example/1", "refs/checkpoints/example/2"]
    tui = h.TuiController(session)
    with (patch.object(h.STATE, "TUI", tui), patch.object(h.STATE, "JSON_MODE", False),
          patch.object(sys.stdin, "isatty", return_value=True),
          patch.object(h.sessions, "ckpt_refs", return_value=refs),
          patch.object(h.sessions, "git_rewind", return_value="rewound") as rewind):
        for confirmation in (("ctrl", "c"), ("char", "y")):
            tui._run_command("/rewind 1 hard")
            assert tui.status["working"]
            event = tui.event_queue.get(timeout=2)
            assert event[0] == "confirm"
            tui._process_event(event)
            rewind.assert_not_called()
            tui.handle_key(confirmation)
            tui._process_event(tui.event_queue.get(timeout=2))
            idle = tui.event_queue.get(timeout=2)
            assert idle[0] == "idle"
            tui._process_event(idle)
            assert not tui.status["working"] and tui.confirm_prompt is None
        rewind.assert_called_once_with(refs[0], hard=True)
        assert any(b.get("text") == "hard rewind cancelled" for b in tui.transcript)
        assert tui.transcript[-1]["text"] == "rewound"


def test_block_lines():
    tui = h.TuiController(MockSession())
    lines = tui._block_lines({"type": "user", "text": "hi there"}, 40)
    assert any("you" in seg[0] for seg in lines[0])
    lines = tui._block_lines({"type": "assistant", "text": "response text"}, 40)
    assert lines[0][0][0] == "response text"


def test_handle_key():
    tui = h.TuiController(MockSession())
    tui.handle_key(("char", "h"))
    tui.handle_key(("char", "i"))
    assert tui.input_buffer == "hi"
    tui.handle_key(("backspace",))
    assert tui.input_buffer == "h"
    tui.handle_key(("ctrl", "u"))
    assert tui.input_buffer == ""
    tui.scroll_offset = 5
    tui.handle_key(("end",))
    assert tui.scroll_offset == 0
    tui.handle_key(("up",))
    assert tui.scroll_offset == 1


def test_steering_while_working():
    tui = h.TuiController(MockSession())
    tui.status["working"] = True
    tui.input_buffer = "steer this"
    tui.handle_key(("enter",))
    assert tui.steering_queue.get_nowait() == "steer this"
    assert tui.pending_message is None


def test_command_dispatch():
    tui = h.TuiController(MockSession())
    tui.input_buffer = "/mode plan"
    action = tui.handle_key(("enter",))
    assert action is None
    assert h.PERMISSIONS.get("mode") == "plan"
    h.PERMISSIONS["mode"] = "edit"  # restore


def test_quit_command():
    tui = h.TuiController(MockSession())
    tui.input_buffer = "/quit"
    assert tui.handle_key(("enter",)) == "quit"


def test_strip_ansi():
    # basic SGR color codes
    assert h.strip_ansi("\x1b[36mhello\x1b[0m") == "hello"
    # truecolor fg + bg
    assert h.strip_ansi("\x1b[38;2;255;0;0m\x1b[48;2;0;0;255mx\x1b[0m") == "x"
    # dim + reset (as produced by dim())
    assert h.strip_ansi("\x1b[2margs\x1b[0m") == "args"
    # plain text untouched
    assert h.strip_ansi("plain text") == "plain text"
    # mixed
    assert h.strip_ansi("\x1b[36m⚙\x1b[0m bash") == "⚙ bash"


def test_log_event_strips_ansi():
    """Regression: log messages embed cyan()/dim() ANSI codes. If they reach
    the transcript raw, the diff renderer writes ESC bytes to the terminal and
    the display state gets corrupted (colors bleed screen-wide)."""
    tui = h.TuiController(MockSession())
    colored = "\x1b[36m⚙\x1b[0m \x1b[36mbash\x1b[0m\x1b[2m(command='ls')\x1b[0m"
    tui.event_queue.put(("log", colored))
    tui.drain_events()
    block = tui.transcript[-1]
    assert block["type"] == "info"
    assert "\x1b" not in block["text"], "ESC byte leaked into transcript"
    assert block["text"] == "⚙ bash(command='ls')"


def test_tool_result_strips_ansi():
    """Regression: command output may contain color codes."""
    tui = h.TuiController(MockSession())
    tui.event_queue.put(("tool_call", "bash", '{"command":"ls --color"}'))
    tui.event_queue.put(("tool_result", "bash", "\x1b[32mfile.txt\x1b[0m"))
    tui.drain_events()
    block = tui.transcript[-1]
    assert block["done"]
    assert "\x1b" not in block["result"], "ESC byte leaked into tool result"
    assert block["result"] == "file.txt"


def test_frame_text_rejects_control_chars():
    """Defensive: even if ANSI leaks past the event handlers, Frame.text must
    never write control characters (ESC etc.) into cells."""
    f = h.Frame(20, 2)
    f.text(0, 0, "a\x1b[36mb", h._sgr())  # ESC embedded mid-string
    chars = [f.cells[0][i][0] for i in range(4)]
    assert "\x1b" not in chars, "ESC byte written into a cell"
    assert all(ord(c) >= 32 for c in chars), "control char written into a cell"


def test_color_mode_detection():
    import os
    saved_mode = h._COLOR_MODE
    saved_env = {k: os.environ.get(k) for k in ("COLORTERM", "TERM", "NO_COLOR", "HARNESS_COLOR")}
    try:
        def detect(**env):
            for k in saved_env:
                os.environ.pop(k, None)
            os.environ.update(env)
            h.STATE._COLOR_MODE = None
            return h.color_mode()

        assert detect(TERM="xterm-256color", COLORTERM="truecolor") == "truecolor"
        assert detect(TERM="xterm") == "256", "bare xterm must not get truecolor"
        assert detect(TERM="tmux-256color") == "256"
        assert detect(TERM="linux") == "16"
        assert detect(TERM="") == "16"
        assert detect(TERM="xterm", NO_COLOR="1") == "none"
        assert detect(TERM="linux", HARNESS_COLOR="truecolor") == "truecolor"
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        h.STATE._COLOR_MODE = saved_mode


def test_sgr_capability_fallback():
    """Regression: unconditional truecolor codes get misparsed on non-truecolor
    terminals — #2a2a2a=(42,42,42) contains 42=green-bg, painting the whole UI
    green. 256/16 modes must never emit 38;2/48;2 sequences."""
    saved = h._COLOR_MODE
    try:
        h.STATE._COLOR_MODE = "256"
        s = h._sgr(fg=h.TUI_THEME["thumb"], bg=h.TUI_THEME["chip"])
        assert "38;2;" not in s and "48;2;" not in s
        assert "38;5;" in s and "48;5;" in s
        h.STATE._COLOR_MODE = "16"
        s = h._sgr(fg=h.TUI_THEME["fg"], bg=h.TUI_THEME["bg"])
        assert "38;" not in s and "48;" not in s, "16-color mode must use basic codes"
        # near-black theme bg must map to black (40), not green (42)
        assert "\x1b[40m" in s
        h.STATE._COLOR_MODE = "truecolor"
        assert "38;2;" in h._sgr()
        h.STATE._COLOR_MODE = "none"
        s = h._sgr(fg=h.TUI_THEME["accent"], bold=True)
        assert "38;" not in s and "48;" not in s and "\x1b[1m" in s
    finally:
        h.STATE._COLOR_MODE = saved


def test_sgr_resets_attributes():
    """Every style must start with a full reset — otherwise bold/dim/reverse
    from a previous cell leaks into the next style (white bars bug)."""
    plain = h._sgr()
    assert plain.startswith("\x1b[0m")
    bold = h._sgr(bold=True)
    assert bold.startswith("\x1b[0m") and "\x1b[1m" in bold
    assert "\x1b[1m" not in plain


def test_wrap_preserves_indentation():
    assert h.wrap_text("    def foo():", 60) == ["    def foo():"]
    assert h.wrap_text("        return 1", 60) == ["        return 1"]
    # continuation lines keep the indent too
    out = h.wrap_text("    aaa bbb ccc", 9)
    assert all(ln.startswith("    ") for ln in out), out
    assert all(len(ln) <= 9 for ln in out), out
    # whitespace-only line survives
    assert h.wrap_text("   ", 60) == ["   "]


def test_status_prompt_readline_markers():
    class S:
        messages = [{"role": "system", "content": "x"}]
    saved = dict(h.MODE_COLOR)
    try:
        # force a colored prompt regardless of tty
        h.MODE_COLOR.update({m: (lambda t: "\x1b[32m" + t + "\x1b[0m")
                             for m in ("plan", "edit", "yolo")})
        p = h._status_prompt(S())
        try:
            import readline  # noqa: F401
            has_readline = True
        except ImportError:
            has_readline = False
        if has_readline:
            assert "\x01\x1b[32m" in p and "\x1b[0m\x02" in p, \
                "readline non-printing markers missing"
        else:
            assert "\x01" not in p
    finally:
        h.MODE_COLOR.clear()
        h.MODE_COLOR.update(saved)


def test_command_menu_items():
    # "/" lists every command with a description
    items = h.command_menu_items("/")
    assert len(items) == len(h.COMMAND_SPECS)
    assert all(desc for _, _, desc in items)
    # prefix filters
    items = h.command_menu_items("/mo")
    assert [label for _, label, _ in items] == ["/mode", "/model", "/models"]
    # commands with args complete with a trailing space
    assert h.command_menu_items("/mod")[0][0] == "/mode "
    # exact command with args -> value menu with descriptions
    vals = h.command_menu_items("/mode")
    assert [v for _, v, _ in vals] == ["plan", "edit", "yolo"]
    assert all(d for _, _, d in vals)
    # value prefix filters; exact invocation -> no menu (Enter runs it)
    assert [v for _, v, _ in h.command_menu_items("/mode p")] == ["plan"]
    assert h.command_menu_items("/mode plan") == []
    assert h.command_menu_items("/quit") == []
    assert [v for _, v, _ in h.command_menu_items("/think o")] == ["on", "off"]
    assert h.command_menu_items("/think of") == [("/think off", "off", h.COMMAND_SPECS["/think"][1]["off"])]
    # plain text / unknown command -> nothing
    assert h.command_menu_items("hello") == []
    assert h.command_menu_items("/nope") == []


def test_dropdown_keyboard_flow():
    tui = h.TuiController(MockSession())
    for ch in "/mo":
        tui.handle_key(("char", ch))
    assert [label for _, label, _ in tui.menu_items()] == ["/mode", "/model", "/models"]
    # Tab completes to "/mode " (first item) and opens the value menu
    tui.handle_key(("tab",))
    assert tui.input_buffer == "/mode "
    assert [v for _, v, _ in tui.menu_items()] == ["plan", "edit", "yolo"]
    # arrows navigate the menu instead of scrolling
    tui.handle_key(("down",))
    assert tui.menu_index == 1 and tui.scroll_offset == 0
    tui.handle_key(("up",))
    tui.handle_key(("up",))  # wraps to last
    assert tui.menu_index == 2
    # Enter on a complete dropdown item ('yolo') runs the command immediately
    tui.handle_key(("enter",))
    assert h.PERMISSIONS.get("mode") == "yolo"
    assert tui.input_buffer == ""
    assert tui.menu_items() == []
    h.PERMISSIONS["mode"] = "edit"  # restore


def test_dropdown_enter_and_escape():
    tui = h.TuiController(MockSession())
    # Tab on a partial command completes without dispatching
    tui.input_buffer = "/qui"
    tui.input_cursor = 4
    assert tui.handle_key(("tab",)) is None
    assert tui.input_buffer == "/quit"
    # Enter on a complete dropdown command executes immediately (no double-Enter)
    tui_exec = h.TuiController(MockSession())
    tui_exec.input_buffer = "/qui"
    tui_exec.input_cursor = 4
    assert tui_exec.handle_key(("enter",)) == "quit"
    # Enter on a command requiring an argument completes and opens its value menu
    tui_arg = h.TuiController(MockSession())
    tui_arg.input_buffer = "/mod"
    tui_arg.input_cursor = 4
    assert tui_arg.handle_key(("enter",)) is None
    assert tui_arg.input_buffer == "/mode "
    # Enter on a value menu item ('plan') executes immediately
    old_mode = h.PERMISSIONS.get("mode")
    try:
        assert tui_arg.handle_key(("enter",)) is None
        assert tui_arg.input_buffer == ""
        assert h.PERMISSIONS.get("mode") == "plan"
    finally:
        if old_mode is None:
            h.PERMISSIONS.pop("mode", None)
        else:
            h.PERMISSIONS["mode"] = old_mode
    # Escape dismisses the menu; typing re-opens it
    tui2 = h.TuiController(MockSession())
    tui2.input_buffer = "/m"
    tui2.input_cursor = len(tui2.input_buffer)
    assert tui2.menu_items()
    tui2.handle_key(("escape",))
    assert tui2.menu_items() == []
    tui2.handle_key(("char", "o"))
    assert tui2.menu_items()  # changed input re-opens
    # arrows scroll again while dismissed
    tui2.handle_key(("escape",))
    tui2.handle_key(("up",))
    assert tui2.scroll_offset == 1


def test_wide_chars_frame_and_diff():
    """Regression: the footer emoji (wide, 2 columns) was modeled as 1 cell,
    so every partial diff repaint after it landed a column off — garbage
    accumulated in the stats/prompt bars after dropdown use."""
    f = h.Frame(20, 2)
    x = f.text(0, 0, "📁abc", h._sgr())
    assert x == 5, "wide char must advance 2 columns"
    assert f.cells[0][0][0] == "📁" and f.cells[0][1][0] == ""  # continuation
    assert f.cells[0][2][0] == "a"
    out = f.render()
    assert out.count("📁") == 1, "wide char emitted once, continuation skipped"

    # simulate a width-aware terminal applying full + diff renders
    def replay(states):
        cols, rows = 20, 2
        grid = [[" "] * cols for _ in range(rows)]
        fr = h.Frame(cols, rows)
        import re as _re
        for text in states:
            fr.clear()
            fr.text(0, 0, text, h._sgr())
            out = fr.render()
            r = c = 0
            i = 0
            while i < len(out):
                ch = out[i]
                if ch == "\x1b":
                    m = _re.match(r"\x1b\[([0-9;?]*)([@-~])", out[i:])
                    if m and m.group(2) == "H":
                        p = m.group(1).split(";")
                        r = int(p[0]) - 1 if p[0] else 0
                        c = int(p[1]) - 1 if len(p) > 1 and p[1] else 0
                    i += m.end() if m else 1
                    continue
                if ch == "\r":
                    c = 0
                elif ch == "\n":
                    r += 1
                elif ord(ch) >= 32:
                    w = 2 if h._ch_width(ch) == 2 else 1
                    grid[r][c] = ch
                    if w == 2:
                        grid[r][c + 1] = ""
                    c += w
                i += 1
            expected = list(text)
            # expand expected to display columns
            exp_cells = []
            for ch in text:
                exp_cells.append(ch)
                if h._ch_width(ch) == 2:
                    exp_cells.append("")
            exp_cells += [" "] * (cols - len(exp_cells))
            assert grid[0] == exp_cells, f"terminal grid diverged for {text!r}: {grid[0]}"

    replay(["edit 📁 /tmp", "plan 📁 /tmp", "yolo 📁 /tmp", "edit 📁 /work/proj"])


def test_wrap_wide_chars():
    # CJK chars count as 2 columns in wrapping
    out = h.wrap_text("中文中文中文", 5)
    assert all(h._disp_width(ln) <= 5 for ln in out), out
    assert "".join(out) == "中文中文中文"


def test_md_inline_parsing():
    segs = h._md_inline("a **bold** b *it* c `code` d")
    assert ("bold", "bold") in segs
    assert ("it", "italic") in segs
    assert any(t.strip() == "code" and k == "code" for t, k in segs)
    assert h._md_inline("***x***") == [("x", "bolditalic")]
    assert h._md_inline("__bold words__ ok") == [("bold words", "bold"), (" ok", "plain")]
    # single-word __x__ stays literal (identifier safety, upstream rule)
    assert h._md_inline("use __init__ here") == [("use __init__ here", "plain")]
    assert h._md_inline("a _i_ b") == [("a _i_ b", "plain")]  # single-word _x_ too
    # snake_case identifiers are NOT italics
    assert h._md_inline("use my_var_name here") == [("use my_var_name here", "plain")]
    # streaming-safe: unclosed markers stay literal
    assert h._md_inline("half **bold") == [("half **bold", "plain")]
    assert h._md_inline("a `code") == [("a `code", "plain")]


def _md_plain(lines):
    return ["".join(t for t, _ in ln) for ln in lines]


def test_md_blocks():
    md = "# Title\nsome **bold** text\n- item one\n- item two\n> quoted\n---\n```python\nx = '**not bold**'\n```"
    lines = h.render_markdown(md, 60)
    plain = _md_plain(lines)
    assert "Title" in plain[0] and "#" not in plain[0]
    assert "\x1b[1m" in lines[0][0][1], "heading must be bold"
    # bold segment carries the bold attribute
    bold_line = next(ln for ln in lines if any(t.strip() == "bold" for t, _ in ln))
    assert "\x1b[1m" in next(s for t, s in bold_line if t.strip() == "bold")
    assert any(p.startswith("• item one") for p in plain)
    assert any(p.startswith("▎ quoted") or "▎ quoted" in p for p in plain)
    assert any(set(p) == {"─"} for p in plain if p)
    # fenced code: literal **, panel background, no inline parsing
    code_line = next(ln for ln in lines if any("not bold" in t for t, _ in ln))
    assert any("**not bold**" in t for t, _ in code_line)


def test_md_table_render():
    md = "| Name | Value |\n|------|-------|\n| a | 1 |\n| longer | 22 |"
    lines = h.render_markdown(md, 40)
    plain = _md_plain(lines)
    assert plain[0].startswith("┌") and "┬" in plain[0] and plain[0].endswith("┐")
    assert plain[-1].startswith("└") and "┴" in plain[-1]
    assert any(p.startswith("├") and "┼" in p for p in plain)
    # all rows exactly the same display width (aligned grid)
    widths = {h._disp_width(p) for p in plain}
    assert len(widths) == 1, widths
    assert any("Name" in p and "Value" in p for p in plain)
    assert any("longer" in p and "22" in p for p in plain)
    # header row is bold
    header = next(ln for ln in lines if any("Name" in t for t, _ in ln))
    assert any("Name" in t and "\x1b[1m" in s for t, s in header)


def test_md_table_without_separator():
    """LLMs often omit the |---| separator; consecutive pipe rows still grid."""
    md = "| Name | Qty |\n| apple | 3 |\n| banana | 12 |"
    lines = h.render_markdown(md, 40)
    plain = _md_plain(lines)
    assert plain[0].startswith("┌") and plain[-1].startswith("└")
    assert any("apple" in p for p in plain)
    # a lone pipe line stays a paragraph (needs a second row)
    lines = h.render_markdown("| just one line", 40)
    assert _md_plain(lines)[0] == "| just one line"


def test_md_table_narrow_and_wide():
    md = "| a | b |\n|---|---|\n| 中文测试 | x |"
    lines = h.render_markdown(md, 30)
    plain = _md_plain(lines)
    assert len({h._disp_width(p) for p in plain}) == 1, "wide chars must keep the grid aligned"
    # too narrow: graceful fallback, no crash, content preserved
    lines = h.render_markdown(md, 8)
    joined = "\n".join(_md_plain(lines))
    assert "中文测试" in joined


def test_md_in_assistant_block_cached():
    tui = h.TuiController(MockSession())
    block = {"type": "assistant", "text": "hello **world**"}
    lines = tui._block_lines(block, 40)
    assert any(t.strip() == "world" and "\x1b[1m" in s for ln in lines for t, s in ln)
    assert "_md" in block, "rendered markdown must be cached on the block"
    cache = block["_md"]
    tui._block_lines(block, 40)
    assert block["_md"] is cache, "unchanged block must reuse the cache"
    block["text"] += " more"
    tui._block_lines(block, 40)
    assert block["_md"] is not cache, "changed block must re-render"


def test_md_styled_wrapping():
    segs = h._md_inline("aaaa **bbbb cccc** dddd")
    lines = h._md_wrap_segments(segs, 10)
    plain = ["".join(t for t, _ in ln) for ln in lines]
    assert " ".join(p.strip() for p in plain) == "aaaa bbbb cccc dddd"
    assert all(h._disp_width(p) <= 10 for p in plain), plain
    # bold survives the wrap
    bold = [t for ln in lines for t, fl in ln if fl in ("bold", "bolditalic")]
    assert "bbbb" in "".join(bold) and "cccc" in "".join(bold)


def test_menu_scrolling_window():
    """13 commands, 8-row window: the selection must always be VISIBLE.
    Regression: items past index 7 were selectable via ↓ but never drawn,
    and the highlight compared a window-local index to the absolute one."""
    class RecFrame:
        def __init__(self):
            self.rows = {}
        def fill(self, x, y, w, hh, st):
            pass
        def text(self, x, y, s, st):
            self.rows.setdefault(y, []).append(s)
            return x + len(s)

    tui = h.TuiController(MockSession())
    tui.input_buffer = "/"
    items = tui.menu_items()
    assert len(items) == len(h.COMMAND_SPECS) and len(items) > 8

    def render_text():
        f = RecFrame()
        tui._render_menu(f, items, 2, 96, 25)
        return "\n".join("".join(v) for v in f.rows.values())

    labels = [label for _, label, _ in items]
    total = len(items)
    # top of the list: first item highlighted, last item not yet drawn
    tui.menu_index = 0
    txt = render_text()
    assert f"❯ {labels[0]}" in txt and labels[-1] not in txt and f"1-8/{total}" in txt
    # boundary: idx == n-1 keeps the window at the top
    tui.menu_index = 7
    txt = render_text()
    assert f"❯ {labels[7]}" in txt and labels[0] in txt and f"1-8/{total}" in txt
    # one past the window: it scrolls, selection visible + highlighted
    tui.menu_index = 8
    txt = render_text()
    assert f"❯ {labels[8]}" in txt and labels[0] not in txt and f"2-9/{total}" in txt
    # bottom of the list: last item drawn and highlighted
    tui.menu_index = total - 1
    txt = render_text()
    assert f"❯ {labels[-1]}" in txt and labels[0] not in txt and f"{total - 7}-{total}/{total}" in txt
    # ↑ navigation wraps to the last item and the window follows (unit-level)
    tui.menu_index = 0
    assert tui.handle_key(("up",)) is None   # menu open: up navigates, not scrolls
    assert tui.menu_index == total - 1
    txt = render_text()
    assert f"❯ {labels[-1]}" in txt



def _disp(s):
    return h._disp_width(s)



def test_markdown_inline():
    segs = h._md_inline("Some **bold** and *italic* and `code` here")
    kinds = [k for _, k in segs]
    assert "bold" in kinds and "italic" in kinds and "code" in segs[-2]
    texts = "".join(t for t, _ in segs)
    assert "**" not in texts and "`" not in texts
    # paired-only: an unclosed marker stays literal (streaming-safe)
    segs = h._md_inline("half **bold and *oops")
    assert "**" in "".join(t for t, _ in segs)
    # boundaries: snake_case / __init__ must NOT be styled (underscores
    # only emphasize multi-word spans — this is a coding harness)
    segs = h._md_inline("call snake_case and __init__ now")
    assert all(k == "plain" for _, k in segs), segs
    # ...but multi-word __underscore bold__ still works
    segs = h._md_inline("a __bold phrase__ end")
    assert ("bold phrase", "bold") in segs
    # ***both***
    segs = h._md_inline("a ***big*** end")
    assert ("big", "bolditalic") in segs
    # link -> label + dim url
    segs = h._md_inline("see [docs](http://x.io) now")
    assert ("docs", "link") in segs and ("http://x.io", "linkurl") in segs



def test_markdown_blocks():
    md = ("# Title\n\ntext **b**\n\n- one\n- two **x**\n\n1. first\n\n"
          "> quoted\n\n---\n\n```\ncode line\n```\n")
    lines = h.markdown_lines(md, 40)
    flat = ["".join(t for t, _ in ln) for ln in lines]
    kinds = [k for ln in lines for _, k in ln]
    assert any(t.strip() == "Title" and k == "h1" for ln in lines for t, k in ln)
    assert any(t.strip() == "b" and k == "bold" for ln in lines for t, k in ln)
    bullets = [ln for ln in lines if any(k == "bullet" for _, k in ln)]
    assert len(bullets) == 2 and bullets[0][0] == ("• ", "bullet")
    assert any(ln and ln[0] == ("1. ", "num") for ln in lines)
    assert any("▎ " in "".join(t for t, _ in ln) for ln in lines)
    assert any(k == "hr" for ln in lines for _, k in ln)
    code = [ln for ln in lines if ln and ln[0][1] == "codeblock"]
    assert len(code) == 1 and _disp(code[0][0][0]) == 40    # padded to width
    # unclosed fence (streaming) still renders as a code block
    lines = h.markdown_lines("```\npartial", 40)
    assert any(ln and ln[0][1] == "codeblock" for ln in lines)
    # plain paragraph passes through as plain segments
    lines = h.markdown_lines("just plain text", 40)
    assert lines and all(k == "plain" for ln in lines for _, k in ln)



def test_markdown_integration():
    tui = h.TuiController(MockSession())
    # plain assistant text: unchanged path (existing behavior)
    lines = tui._block_lines({"type": "assistant", "text": "response text"}, 40)
    assert lines[0][0][0] == "response text" and len(lines[0]) == 1
    # markdown assistant text: styled segments via _md_style
    lines = tui._block_lines({"type": "assistant",
                              "text": "# Head\n\n**bold** and `code`"}, 40)
    segs = [seg for ln in lines for seg in ln]
    styles = {s[1] for s in segs}
    assert any(s[0] == "Head" for s in segs)
    assert len(styles) > 1                      # actually styled, not all fg
    # user/reasoning blocks stay raw
    lines = tui._block_lines({"type": "user", "text": "**not rendered**"}, 40)
    assert any("**not rendered**" in s[0] for ln in lines for s in ln)
    # detection regex: no false positives on ordinary prose
    assert not h._has_markdown("a - b and c_d and 2 + 2 = 4")
    assert h._has_markdown("**x**") and h._has_markdown("# x")
    assert h._has_markdown("- item") and h._has_markdown("[a](b)")



def test_confirm_requests_are_fifo_and_cancellable():
    tui = h.TuiController(MockSession())
    e1, e2 = threading.Event(), threading.Event()
    h1, h2 = ["no"], ["no"]
    r1 = ("confirm", "first", e1, h1)
    r2 = ("confirm", "second", e2, h2)
    tui._process_event(r1)
    tui._process_event(r2)
    assert tui.confirm_prompt == "first" and len(tui.confirm_pending) == 1
    tui.handle_key(("char", "y"))
    assert h1[0] == "yes" and e1.is_set()
    assert tui.confirm_prompt == "second" and not e2.is_set()
    tui._process_event(("confirm_timeout", e2))
    assert h2[0] == "no" and e2.is_set()
    assert tui.confirm_prompt is None and not tui.confirm_pending


def test_block_cache_and_viewport_rendering():
    tui = h.TuiController(MockSession())
    for i in range(30):
        tui.transcript.append({"type": "info", "text": f"line-{i}"})
    tui.transcript_version += 1
    first = tui._block_lines(tui.transcript[0], 40)
    assert tui._block_lines(tui.transcript[0], 40) is first
    tui.transcript[0]["text"] = "changed"
    assert tui._block_lines(tui.transcript[0], 40) is not first
    lines, total = tui._viewport_lines(40, 0, 5)
    assert total >= 30 and len(lines) == 5
    assert "line-29" in "".join(t for ln in lines for t, _ in ln)
    lines, _ = tui._viewport_lines(40, 10 ** 6, 5)
    assert "changed" in "".join(t for ln in lines for t, _ in ln)


def test_markdown_tables():
    md = ("| Tool | Status | Notes |\n|------|:------:|------:|\n"
          "| read | **ok** | fast |\n| write | `w` | slower | extra |\n")
    lines = h.markdown_lines(md, 60)
    flat = ["".join(t for t, _ in ln) for ln in lines]
    # borders + separator line
    assert any("├" in f and "┼" in f for f in flat)
    assert sum(1 for f in flat if f.startswith("│")) == 3   # header + 2 body rows
    # inline styles survive inside cells
    assert any(t.strip() == "ok" and k == "bold" for ln in lines for t, k in ln)
    assert any(t.strip() == "w" and k == "code" for ln in lines for t, k in ln)
    # alignment: centered 'ok', right-aligned 'fast'
    assert any("   ok   " in f for f in flat)
    assert any("   fast " in f and " fast" not in f.replace("   fast ", "") for f in flat)
    # every table line fits the width; narrow widths shrink columns
    assert all(h._disp_width(f) <= 60 for f in flat if f.startswith("│"))
    narrow = h.markdown_lines(md, 24)
    nflat = ["".join(t for t, _ in ln) for ln in narrow]
    assert all(h._disp_width(f) <= 24 for f in nflat if f.startswith("│"))
    # a '|'-led line WITHOUT a delimiter row is not a table
    out = h.markdown_lines("a | b | c\n1 | 2 | 3", 40)
    assert not any("│" in "".join(t for t, _ in ln) for ln in out)
    # detection
    assert h._has_markdown("| a | b |\n|---|---|\n| 1 | 2 |")
    assert not h._has_markdown("run ls | grep foo")
    # _block_lines integration: table styles reach the render path
    tui = h.TuiController(MockSession())
    lines = tui._block_lines({"type": "assistant", "text": md}, 60)
    styles = {s for ln in lines for _, s in ln}
    assert h._md_style("tablebar") in styles and h._md_style("h3") in styles




def test_input_cursor_editing_and_paste_sanitizing():
    tui = h.TuiController(MockSession())
    for ch in "abc":
        tui.handle_key(("char", ch))
    tui.handle_key(("left",)); tui.handle_key(("left",))
    tui.handle_key(("char", "X"))
    assert tui.input_buffer == "aXbc" and tui.input_cursor == 2
    tui.handle_key(("delete",))
    assert tui.input_buffer == "aXc"
    tui.handle_key(("ctrl", "a")); tui.handle_key(("delete",))
    assert tui.input_buffer == "Xc"
    tui.handle_key(("ctrl", "e")); tui.handle_key(("char", " "))
    tui.handle_key(("char", "z")); tui.handle_key(("ctrl", "w"))
    assert tui.input_buffer == "Xc "
    tui.handle_key(("paste", "one\ntwo\x1b[31m\r\nthree"))
    assert "\n" not in tui.input_buffer and "\x1b" not in tui.input_buffer
    assert tui.input_buffer.endswith("one two three")


def test_provider_choice_opens_model_submenu():
    tui = h.TuiController(MockSession())
    old_cache = dict(h._MODELS_CACHE)
    old_fetch = h.fetch_models_detail
    old_providers = dict(h.PROVIDERS)
    try:
        h.PROVIDERS["local"] = {"base_url": "http://local/v1", "api_key": "k"}
        h._MODELS_CACHE.clear()
        def fake_fetch(name, force=False):
            h._MODELS_CACHE[name] = (time.monotonic(), [("m1", 1000)])
            return [("m1", 1000)], ""
        h.providers.fetch_models_detail = fake_fetch
        tui.input_buffer = "/models"
        items = [v for v in tui.menu_items() if v[1] == "@local"]
        assert items
        tui._accept_menu(items)
        assert tui.input_buffer == "/models @local:"
        deadline = time.time() + 2
        while time.time() < deadline and not tui.event_queue.empty():
            tui.drain_events()
        # fetch is async; wait for its completion, then models are listed
        deadline = time.time() + 2
        while time.time() < deadline:
            tui.drain_events()
            if [v[1] for v in tui.menu_items()] == ["@local:m1"]:
                break
            time.sleep(0.02)
        assert [v[1] for v in tui.menu_items()] == ["@local:m1"]
    finally:
        h._MODELS_CACHE.clear(); h._MODELS_CACHE.update(old_cache)
        h.providers.fetch_models_detail = old_fetch
        h.STATE.PROVIDERS = old_providers


def test_provider_model_picker_flow_and_render():
    tui = h.TuiController(MockSession())
    old = (dict(h.PROVIDERS), h.ACTIVE_PROVIDER, h.MODEL, dict(h._MODELS_CACHE),
           h.detect_context_tokens, h.fetch_models_detail)
    try:
        h.STATE.PROVIDERS = {
            "env": {"base_url": "http://localhost:8013/v1", "api_key": "ollama", "model": "m0"},
            "vllm": {"base_url": "http://127.0.0.1:9999/v1", "api_key": "k"},
            "openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "UNSET_TEST_KEY_999"},
        }
        h.STATE.ACTIVE_PROVIDER = "env"
        h.STATE.MODEL = "m0"
        h._MODELS_CACHE.clear()
        h._MODELS_CACHE["env"] = (time.monotonic(), [("m0", 32000)])
        h._MODELS_CACHE["vllm"] = (time.monotonic(), [("qwen3-coder", 131072), ("llama-8b", 8192)])
        h.providers.detect_context_tokens = lambda ref=None: 131072
        h.providers.fetch_models_detail = lambda name, force=False: (h._MODELS_CACHE.get(name, (0, []))[1], "")

        # Ctrl-P opens models picker; Tab switches to providers
        tui.handle_key(("ctrl", "p"))
        assert tui.picker is not None and tui.picker["tab"] == "models"
        tui.handle_key(("tab",))
        assert tui.picker["tab"] == "providers"
        # Render into a real Frame to verify no cell/width errors
        f = h.Frame(100, 30)
        tui._render_picker(f, 100, 30)
        rendered = f.render()
        assert "Providers" in rendered and "@vllm" in rendered

        # Type to filter to 'vllm' and press Enter -> selects provider & opens its models
        for ch in "vllm":
            tui.handle_key(("char", ch))
        items = tui._picker_items()
        assert [v[0] for v in items] == ["vllm"]
        tui.handle_key(("enter",))
        assert h.ACTIVE_PROVIDER == "vllm"
        assert tui.picker is not None and tui.picker["tab"] == "models"
        assert tui.picker["provider"] == "vllm"

        # Filter models by substring 'qwen' and press Enter -> switches model & closes picker
        for ch in "qwen":
            tui.handle_key(("char", ch))
        mitems = tui._picker_items()
        assert [v[0] for v in mitems] == ["@vllm:qwen3-coder"]
        tui.handle_key(("enter",))
        assert tui.picker is None
        assert h.MODEL == "@vllm:qwen3-coder" and h.CONTEXT_TOKENS == 131072
    finally:
        h.PROVIDERS.clear(); h.PROVIDERS.update(old[0])
        h.STATE.ACTIVE_PROVIDER, h.STATE.MODEL = old[1], old[2]
        h._MODELS_CACHE.clear(); h._MODELS_CACHE.update(old[3])
        h.providers.detect_context_tokens, h.providers.fetch_models_detail = old[4], old[5]


def test_models_substring_filter_and_clean_providers_menu():
    old = (dict(h.PROVIDERS), h.ACTIVE_PROVIDER, dict(h._MODELS_CACHE))
    try:
        h.STATE.PROVIDERS = {
            "env": {"base_url": "http://localhost:8013/v1", "api_key": "ollama"},
            "openrouter": {"base_url": "https://openrouter.ai/api/v1", "api_key": "sk-or"},
        }
        h.STATE.ACTIVE_PROVIDER = "env"
        h._MODELS_CACHE.clear()
        h._MODELS_CACHE["openrouter"] = (time.monotonic(), [("anthropic/claude-sonnet", 200000)])
        # Substring filtering in /models dropdown
        items = h.command_menu_items("/models sonnet")
        assert [v[1] for v in items] == ["@openrouter:anthropic/claude-sonnet"]
        # Top-level /providers menu does not spam 'default <name>' or 'remove <name>'
        top = [v[1] for v in h.command_menu_items("/providers")]
        assert "openrouter" in top and "default openrouter" not in top and "remove openrouter" not in top
        # Sub-action menu appears when typing '/providers default '
        sub = [v[1] for v in h.command_menu_items("/providers default ")]
        assert "default openrouter" in sub
    finally:
        h.PROVIDERS.clear(); h.PROVIDERS.update(old[0])
        h.STATE.ACTIVE_PROVIDER = old[1]
        h._MODELS_CACHE.clear(); h._MODELS_CACHE.update(old[2])


def test_at_file_dropdown_completion():
    import tempfile
    old_cwd = h.CWD
    try:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "alpha.py").write_text("print(1)\n")
            (root / "sub").mkdir()
            (root / "sub" / "beta.py").write_text("print(2)\n")
            (root / ".git").mkdir()
            (root / ".git" / "ignored.py").write_text("nope\n")
            h.STATE.CWD = root
            tui = h.TuiController(MockSession())
            for ch in "check @bet":
                tui.handle_key(("char", ch))
            items = tui.menu_items()
            assert [v[1] for v in items] == ["@sub/beta.py"], items
            tui.handle_key(("tab",))
            assert tui.input_buffer == "check @sub/beta.py "
            assert not any("ignored" in v[1] for v in h._at_file_menu_items("@", 1))
    finally:
        h.STATE.CWD = old_cwd


def test_tui_history_navigation_and_persistence():
    import tempfile
    old_home = h.HARNESS_HOME
    try:
        with tempfile.TemporaryDirectory() as d:
            h.STATE.HARNESS_HOME = Path(d)
            tui = h.TuiController(MockSession())
            tui._record_history("first prompt")
            tui._record_history("second prompt")
            tui.input_buffer = "draft"
            tui.input_cursor = 5
            tui.handle_key(("alt", b"p"))
            assert tui.input_buffer == "second prompt"
            tui.handle_key(("alt", b"p"))
            assert tui.input_buffer == "first prompt"
            tui.handle_key(("alt", b"n"))
            assert tui.input_buffer == "second prompt"
            tui.handle_key(("ctrl", "n"))
            assert tui.input_buffer == "draft"
            # Reload in a fresh controller verifies disk persistence
            tui2 = h.TuiController(MockSession())
            assert tui2.history[-2:] == ["first prompt", "second prompt"]
    finally:
        h.STATE.HARNESS_HOME = old_home


def test_provider_credentials_are_hidden_and_omitted_from_tui_history():
    with tempfile.TemporaryDirectory() as directory, patch.object(h.STATE, "HARNESS_HOME", Path(directory)):
        history = Path(directory) / "history"
        history.write_text("previous prompt\n /providers key tester previous-key\n"
                           "/providers\tadd tester https://example.test previous-add-key\n")
        history.chmod(0o644)
        with patch.object(h.commands, "cmd_providers", return_value="provider updated") as update:
            tui = h.TuiController(MockSession())
            assert tui.history == ["previous prompt"]
            for command in ("/providers\tkey tester secret-key",
                            "/providers\nadd tester https://example.test secret-add-key"):
                tui.input_buffer = command
                tui.input_cursor = len(command)
                frame = h.Frame(100, 4)
                tui._render_input(frame, 0, 0, 100, 3)
                rendered = frame.render()
                assert "secret" not in rendered and "*" in rendered
                assert tui.menu_items() == []
                tui.handle_key(("enter",))
            assert update.call_count == 2
            assert update.call_args.args[0] == "add tester https://example.test secret-add-key"
            assert tui.history == ["previous prompt"]
            assert history.read_text() == "previous prompt\n"
            assert history.stat().st_mode & 0o777 == 0o600


def test_readline_history_scrubs_inline_provider_keys():
    with tempfile.TemporaryDirectory() as directory:
        history = Path(directory) / "history"
        history.write_text("saved prompt\n/providers key tester old-key\n"
                           "/providers add tester https://example.test old-add-key\n")
        history.chmod(0o644)
        result = subprocess.run([sys.executable, "-c", """
from unittest.mock import patch
from indiecode import commands
try:
    import readline
except ImportError:
    raise SystemExit(77)

class Session:
    messages = []

    def close(self):
        pass

inputs = iter(['/providers\\tkey tester new-key',
               '/providers add tester https://example.test new-add-key', '/quit'])
with patch('builtins.input', side_effect=inputs), patch.object(commands, 'cmd_providers'):
    commands.repl(Session())
items = [readline.get_history_item(i + 1) for i in range(readline.get_current_history_length())]
assert items == ['saved prompt', '/quit'], items
"""], cwd=Path(__file__).resolve().parent.parent,
            env=dict(os.environ, HOME=directory, INDIECODE_HOME=directory),
            capture_output=True, text=True, timeout=5)
        if result.returncode != 77:  # readline is optional
            assert result.returncode == 0, result.stderr
            saved = history.read_text()
            assert "/quit" in saved and "key" not in saved
            assert history.stat().st_mode & 0o777 == 0o600


def test_trust_revoke_removes_project_integrations_from_running_session():
    session = MockSession()
    session.trusted = True
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        project = root / "project"
        home = root / "home"
        plugins = project / ".indiecode" / "plugins"
        plugins.mkdir(parents=True)
        (plugins / "example.py").write_text(
            "def register(r):\n    r.add_tool('project_tool', 'Project tool', "
            "{'type':'object'}, lambda: 'ok')\n")
        (plugins.parent / "hooks.json").write_text('{"on_turn_start": ["echo starting"]}')
        mcp_path = Path(__file__).resolve().parent.parent / "examples" / "test_mcp_server.py"
        (plugins.parent / "mcp.json").write_text(json.dumps({
            "mcpServers": {"project": {"command": sys.executable, "args": [str(mcp_path)]}}
        }))
        with patch.multiple(
            h.STATE, CWD=project, HARNESS_HOME=home, TRUST_FILE=home / "trust.json",
            TRUST_STORE={}, SESSION_TRUST=True, TUI=None, CAPABILITIES=None,
            ALL_CAPABILITIES=[], TOOLS={}, TOOL_SCHEMAS=[], SYSTEM_PROMPT="",
            MCP_CONNECTIONS=[], _registry=h.PluginRegistry(),
        ):
            h.set_trusted(project, True)
            try:
                h.install_capabilities(h.build_capabilities())
                assert "project_tool" in h.TOOLS and h.CAPABILITIES.plugins.hooks_turn_start
                assert "mcp__project__add" in h.TOOLS
                mcp_server = h.MCP_CONNECTIONS[0][0]
                assert mcp_server.proc is not None
                tui = h.TuiController(session)
                tui._run_command("/trust revoke")
                assert not session.trusted and not h.is_trusted(project)
                assert json.loads(h.TRUST_FILE.read_text()) == {}
                assert "project_tool" not in h.TOOLS and "mcp__project__add" not in h.TOOLS
                assert not h.CAPABILITIES.plugins.hooks_turn_start and mcp_server.proc is None
                assert "revoked trust" in tui.transcript[-1]["text"]
            finally:
                h.CAPABILITIES.stop_mcp()


def test_copy_command_extracts_reply_and_code_block():
    sess = MockSession()
    sess.messages.append({"role": "assistant", "content": "Here:\n```python\nprint(42)\n```\ndone"})
    copied = []
    old_osc = h._osc52_copy
    h.core._osc52_copy = lambda txt: (copied.append(txt), True)[1]
    try:
        out_last = h.cmd_copy("", sess)
        assert "copied" in out_last and copied[-1].startswith("Here:")
        out_code = h.cmd_copy("code", sess)
        assert "copied" in out_code and copied[-1] == "print(42)"
    finally:
        h.core._osc52_copy = old_osc


def test_fmt_ctx_millions_and_thousands():
    assert h._fmt_ctx(1048570) == "1M"
    assert h._fmt_ctx(1048576) == "1M"
    assert h._fmt_ctx(1000000) == "1M"
    assert h._fmt_ctx(2097152) == "2M"
    assert h._fmt_ctx(1500000) == "1.5M"
    assert h._fmt_ctx(262144) == "262k"
    assert h._fmt_ctx(128000) == "128k"
    assert h._fmt_ctx(999) == "999"
    assert h._fmt_ctx(None) == "?"


def test_paste_image_path_and_clipboard_attach():
    import tempfile
    old_cwd = h.CWD
    old_paste = h._paste_clipboard_image
    try:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            h.STATE.CWD = root
            img = root / "shot.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
            spaced = root / "my shot.png"
            spaced.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

            tui = h.TuiController(MockSession())
            # Drag-and-drop / pasted file:// URL auto-attaches as @path
            tui.handle_key(("paste", f"file://{img}"))
            assert tui.input_buffer == f"@{img} ", tui.input_buffer

            # Spaced path gets quoted and parsed by make_user_message
            tui2 = h.TuiController(MockSession())
            tui2.handle_key(("paste", f'"{spaced}"'))
            assert tui2.input_buffer == f'@"{spaced}" ', tui2.input_buffer
            parts = h.make_user_message("describe " + tui2.input_buffer, base=root)
            assert isinstance(parts, list) and any(p.get("type") == "image_url" for p in parts)

            # Ctrl-V attaches clipboard image
            h.core._paste_clipboard_image = lambda: (img, "")
            tui3 = h.TuiController(MockSession())
            tui3.handle_key(("ctrl", "v"))
            assert tui3.input_buffer == f"@{img} "
    finally:
        h.STATE.CWD = old_cwd
        h.core._paste_clipboard_image = old_paste


def test_ui_polish_welcome_diff_todos_multiline():
    tui = h.TuiController(MockSession())
    # Welcome card renders into a real Frame when transcript is empty
    f = h.Frame(100, 30)
    tui._render_welcome(f, 3, 20, 2, 96)
    assert "indiecode" in f.render()
    # Context progress bar thresholds
    assert tui._ctx_bar(20)[1] == h.TUI_THEME["green"]
    assert tui._ctx_bar(75)[1] == h.TUI_THEME["yellow"]
    assert tui._ctx_bar(90)[1] == h.TUI_THEME["red"]
    # Colorized tool diff & Ctrl-O expand toggle
    blk = {"type": "tool", "name": "edit", "args": "a.py", "done": True,
           "result": "edited a.py\n--- a.py\n+++ a.py\n@@ -1 +1 @@\n-old\n+new\n" + "\n".join(f"+l{i}" for i in range(20))}
    compact = tui._block_lines(blk, 80)
    tui.handle_key(("ctrl", "o"))
    assert tui.expand_tools is True
    expanded = tui._block_lines(blk, 80)
    assert len(expanded) > len(compact)
    # Multi-line composer via Alt-Enter
    tui.input_buffer = "line1"
    tui.input_cursor = 5
    tui.handle_key(("alt", b"\r"))
    tui.handle_key(("char", "2"))
    assert tui.input_buffer == "line1\n2" and tui._input_lines_count(80) == 2
    # Live todo event updates pinned checklist
    tui._process_event(("todos", [{"content": "step 1", "status": "done"},
                                  {"content": "step 2", "status": "in_progress"}]))
    assert len(tui.todos) == 2


def test_inline_working_spinner_pad_disp_and_multiline_arrows():
    tui = h.TuiController(MockSession())
    f = h.Frame(80, 10)
    # Idle separator: solid dashes, no 'working'
    tui._render_input_separator(f, 2, 5, 76)
    assert "working" not in f.render()
    # Working separator: shows inline spinner + 'working'
    tui.status["working"] = True
    tui.status["thinking"] = True
    tui._stream_start = time.time() - 3
    f2 = h.Frame(80, 10)
    tui._render_input_separator(f2, 2, 5, 76)
    out = f2.render()
    assert "working" in out and "thinking" in out
    # Display-width-aware padding handles wide characters without column drift
    padded = h._pad_disp("你好", 8)
    assert h._disp_width(padded) == 8
    # Multi-line composer ↑ / ↓ moves cursor across lines instead of scrolling
    tui.status["working"] = False
    tui.input_buffer = "first\nsecond\nthird"
    tui.input_cursor = len(tui.input_buffer)
    tui.handle_key(("up",))
    assert tui.input_buffer[:tui.input_cursor].count("\n") == 1 and tui.scroll_offset == 0
    tui.handle_key(("down",))
    assert tui.input_buffer[:tui.input_cursor].count("\n") == 2


def test_terminal_size_fallback_uses_shutil():
    """Terminal.size() falls back to shutil.get_terminal_size when stdout is not a tty."""
    import os
    from indiecode.tui import rendering
    assert not hasattr(rendering, "load_theme")  # orphaned broken duplicate removed
    old_get = os.get_terminal_size
    def _fail(*args, **kwargs):
        raise OSError("not a tty")
    os.get_terminal_size = _fail
    try:
        sz = rendering.Terminal().size()
        assert sz.columns > 0 and sz.lines > 0
    finally:
        os.get_terminal_size = old_get


def test_frame_strips_bidi_format_chars():
    """Frame.text() strips Unicode Cf bidi overrides (e.g. U+202E) to prevent visual spoofing."""
    f = h.Frame(40, 2)
    f.text(0, 0, "hello\u202eworld\u200b!", "")
    rendered = f.render()
    assert "\u202e" not in rendered and "\u200b" not in rendered
    assert "helloworld!" in rendered


def test_shift_tab_armed_yolo_and_double_ctrl_c_exit():
    """Shift-Tab cycles edit->plan->[armed]->yolo->edit (any key cancels arm);
    idle Ctrl-C requires a second press within 1.5s to quit and aborts when working."""
    old_mode, old_pmode = h.STATE.MODE, h.STATE.PERMISSIONS.get("mode")
    try:
        h.STATE.MODE = "edit"
        h.STATE.PERMISSIONS["mode"] = "edit"
        tui = h.TuiController(MockSession())

        # Shift-Tab parsed from \x1b[Z
        seq = iter([b"\x1b", b"[", b"Z"])
        old_rb = h.tui_rendering._read_byte
        h.tui_rendering._read_byte = lambda _t: next(seq, None)
        try:
            assert h.read_key(0.01) == ("shift_tab",)
        finally:
            h.tui_rendering._read_byte = old_rb

        # edit -> plan
        assert tui.handle_key(("shift_tab",)) is None
        assert h.PERMISSIONS["mode"] == "plan" and not tui._yolo_armed
        # plan -> armed (NOT yolo yet!)
        assert tui.handle_key(("shift_tab",)) is None
        assert h.PERMISSIONS["mode"] == "plan" and tui._yolo_armed
        # Any other key disarms yolo cleanly
        tui.handle_key(("char", "x"))
        assert h.PERMISSIONS["mode"] == "plan" and not tui._yolo_armed
        tui.input_buffer = ""; tui.input_cursor = 0
        # Arm again, then immediate Shift-Tab enters yolo
        tui.handle_key(("shift_tab",))
        assert tui._yolo_armed and h.PERMISSIONS["mode"] == "plan"
        tui.handle_key(("shift_tab",))
        assert h.PERMISSIONS["mode"] == "yolo" and not tui._yolo_armed
        # Leaving yolo is a single Shift-Tab straight back to edit
        tui.handle_key(("shift_tab",))
        assert h.PERMISSIONS["mode"] == "edit"

        # Working Ctrl-C aborts instead of quitting
        tui.status["working"] = True
        assert tui.handle_key(("ctrl", "c")) is None
        assert tui.abort_event.is_set()
        tui.status["working"] = False
        tui.abort_event.clear()

        # First idle Ctrl-C arms exit (does not quit); other key cancels
        assert tui.handle_key(("ctrl", "c")) is None
        assert tui._ctrl_c_ts > 0
        tui.handle_key(("char", "a"))
        assert tui._ctrl_c_ts == 0.0
        # Expired window does not quit
        tui._ctrl_c_ts = time.monotonic() - 5.0
        assert tui.handle_key(("ctrl", "c")) is None
        # Immediate second Ctrl-C quits
        assert tui.handle_key(("ctrl", "c")) == "quit"
    finally:
        h.STATE.MODE = old_mode
        if old_pmode is not None:
            h.STATE.PERMISSIONS["mode"] = old_pmode
        else:
            h.STATE.PERMISSIONS.pop("mode", None)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  {t.__name__} OK")
    print(f"\nALL {len(tests)} TUI TESTS PASSED")
