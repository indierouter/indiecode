"""Interactive TUI controller; rendering primitives live in tui.rendering."""
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from .. import commands as _commands
from .. import core as _core
from .. import providers as _providers
from .. import sessions as _sessions
from .. import subagents as _subagents
from ..execution_context import _TOOL_CONTEXT
from ..state import STATE, __version__, _redact, strip_ansi
from . import rendering as _rendering
from .panel import Panel, shortcuts, split_diff
from .rendering import (Frame, TUI_THEME, SPINNER, _ch_width, _disp_width,
                        _has_markdown, _md_style, _pad_disp, _sgr, _trunc_disp,
                        markdown_lines, read_key, wrap_text)

class TuiController:
    """Owns all display state. The main thread mutates it (render + input);
    the worker thread only puts events on `event_queue`, so display state
    needs no locks."""

    def __init__(self, session):
        self.session = session
        self.tabs = [Path(str(getattr(session, "path", ""))).stem]
        self.drafts = {}
        self.shortcuts = shortcuts(STATE.HARNESS_HOME)
        self.transcript = []          # list of display blocks (the MAIN view)
        self.views = {"main": self.transcript}  # per-agent transcripts
        self.view = "main"           # currently displayed view
        self._view_scroll = {}       # saved scroll offset per view
        self.transcript_version = 0   # bumped on every change (render cache)
        self.input_buffer = ""
        self.input_cursor = 0       # character offset, not display column
        self.history = self._load_history()
        self.history_index = len(self.history)
        self._history_draft = ""
        self.menu_index = 0           # slash-command dropdown selection
        self.menu_dismissed = False   # Esc hides the menu until input changes
        self.scroll_offset = 0        # 0 = stick to bottom
        self.pending_message = None
        self.status = {"working": False, "thinking": False, "usage": {}}
        self.event_queue = queue.Queue()
        self.steering_queue = queue.Queue()
        self.abort_event = threading.Event()
        self._rewinding = False
        # confirmation overlay
        self.confirm_prompt = None
        self.confirm_event = None
        self.confirm_holder = None
        self.confirm_pending = []  # FIFO of ("confirm", prompt, event, holder) 4-tuples
        # interactive provider/model picker overlay
        self.picker = None          # None or {"tab": "providers"|"models", "query": "", "index": 0, "provider": None}
        self.panel = None
        self.low_bandwidth = _rendering._env("INDIECODE_LOW_BANDWIDTH", "HARNESS_LOW_BANDWIDTH").lower() in ("1", "true", "yes", "on")
        self._last_paint = 0.0
        self._paint_requested = False
        self._running_shell = False
        self._pending_fetches = 0   # active async model-list fetches (drives TUI repaint)
        self.expand_tools = False   # Ctrl-O toggles full tool output / diffs
        self._yolo_armed = False    # Shift-Tab after plan arms yolo; second press enters
        self._ctrl_c_ts = 0.0       # monotonic ts of first idle Ctrl-C (double-press to quit)
        self.todos = []             # live pinned todo checklist
        self._term = None           # bound Terminal for $EDITOR suspend/resume
        self._branch_cache = (0.0, "")  # (monotonic_ts, badge)
        self._tok_est_cache = (-1, -1, 0)  # (msg_count, last_msg_len, tokens)
        # streaming state
        self._assistant_block = None
        self._reasoning_block = None
        self._stream_start = 0.0
        self._stream_chars = 0
        # render cache
        self._lines_cache = None
        self._cache_version = -1
        self._cache_width = 0
        self._frame = None
        self._frame_cols = 0
        self._frame_rows = 0

    # --- views (subagent transcripts) -------------------------------------

    def switch_view(self, name: str):
        """Display another agent's transcript (main = the main conversation)."""
        if name not in self.views or name == self.view:
            return
        self._view_scroll[self.view] = self.scroll_offset
        self.view = name
        self.scroll_offset = self._view_scroll.get(name, 0)
        self._assistant_block = None   # streaming blocks belong to main only
        self._reasoning_block = None
        self.transcript_version += 1

    def _view_for(self, name: str) -> list:
        """The (created-if-needed) transcript list for a subagent view."""
        if name not in self.views:
            self.views[name] = []
        return self.views[name]

    def _replace_session(self, session, action="resume"):
        old = Path(str(getattr(self.session, "path", ""))).stem
        new = Path(str(session.path)).stem
        if new not in self.tabs:
            if len(self.tabs) == 9:
                discarded = self.tabs.pop(0 if self.tabs[0] != old else 1)
                self.drafts.pop(discarded, None)
            self.tabs.append(new)
        self.drafts[old] = (self.input_buffer, self.input_cursor)
        self._set_composer(*self.drafts.pop(new, ("", 0)))
        self.history_index = len(self.history)
        self._history_draft = ""
        self.session = session
        self._replay_session()
        self.todos = []
        verb = {"resume": "resumed", "branch": "branched", "new": "new session"}[action]
        self._info(f"{verb} {session.path}")

    def _replay_session(self):
        self.transcript = []
        self.views = {"main": self.transcript}
        self.view = "main"
        self._view_scroll = {}
        self.scroll_offset = 0
        self._assistant_block = None
        self._reasoning_block = None
        self._tok_est_cache = (-1, -1, 0)
        for m in self.session.messages:
            role, content = m.get("role"), _core.message_text(m.get("content"))
            if role in ("user", "assistant") and content:
                self.transcript.append({"type": role, "text": content})
        self.status["usage"] = self.session.usage.snapshot()
        self.transcript_version += 1

    # --- confirmation queue (parallel tool calls cannot clobber each other) --

    def _show_confirm(self, event):
        _, self.confirm_prompt, self.confirm_event, self.confirm_holder = event
        self._paint_requested = True

    def _finish_confirm(self, answer):
        if self.confirm_holder is not None:
            self.confirm_holder[0] = answer
        ev = self.confirm_event
        self.confirm_prompt = self.confirm_event = self.confirm_holder = None
        if ev is not None:
            ev.set()
        if self.confirm_pending:
            self._show_confirm(self.confirm_pending.pop(0))

    def _cancel_confirm(self, response_event):
        if self.confirm_event is response_event:
            self._finish_confirm("no")
            return
        for req in list(self.confirm_pending):
            _, _prompt, req_evt, req_holder = req
            if req_evt is response_event:
                self.confirm_pending.remove(req)
                req_holder[0] = "no"
                req_evt.set()
                break

    def cancel_confirmations(self):
        pending, self.confirm_pending = self.confirm_pending, []
        for _, _prompt, req_evt, req_holder in pending:
            req_holder[0] = "no"
            req_evt.set()
        if self.confirm_event is not None:
            self._finish_confirm("no")

    # --- worker -----------------------------------------------------------

    def spawn_worker(self, message):
        if isinstance(message, tuple) and message[0] == "shell":
            return self._spawn_shell(message[1])
        self.transcript.append({"type": "user", "text": message})
        self.transcript.append({"type": "thinking"})
        self.status["working"] = True
        self.status["thinking"] = True
        self.scroll_offset = 0
        self._assistant_block = None
        self._reasoning_block = None
        self._stream_start = time.time()
        self._stream_chars = 0
        self._last_activity_ts = self._stream_start
        self.abort_event.clear()
        self.steering_queue = queue.Queue()  # fresh per turn; drops stale steering
        self.transcript_version += 1
        user_content = _core.make_user_message(message)
        self.session.messages.append({"role": "user", "content": user_content})
        self.session.append({"type": "message",
                             "message": {"role": "user", "content": user_content}})
        t = threading.Thread(target=self._worker_run, daemon=True)
        t.start()
        return t

    def _spawn_shell(self, command):
        self._running_shell = self.status["working"] = True
        self.status["thinking"] = False
        self._stream_start = time.time()
        self._note_activity()
        self.abort_event.clear()
        self.switch_view("main")
        self.scroll_offset = 0
        call_id = "operator-shell"
        self._process_event(("tool_call", "bash", _core.workflows.filter_output(command), call_id))
        thread = threading.Thread(target=self._shell_worker, args=(command, call_id), daemon=True)
        thread.start()
        return thread

    def _shell_worker(self, command, call_id):
        try:
            result = _commands.run_shell(command, abort_event=self.abort_event,
                                         event_queue=self.event_queue, call_id=call_id)
            self.event_queue.put(("tool_result", "bash", result.text, call_id, result.ok))
        except KeyboardInterrupt:
            self.event_queue.put(("tool_result", "bash", "[aborted]", call_id, False))
        except Exception as exc:
            self.event_queue.put(("tool_result", "bash", _redact(exc), call_id, False))
        finally:
            self.event_queue.put(("idle", None))

    def _worker_run(self):
        try:
            _core.run_turn(self.session.messages, self.session,
                     event_queue=self.event_queue,
                     steering_q=self.steering_queue,
                     abort_evt=self.abort_event)
            self.event_queue.put(("done", None))
        except KeyboardInterrupt:
            self.event_queue.put(("aborted", None))
        except Exception as e:
            self.event_queue.put(("error", f"{type(e).__name__}: {e}"))
        finally:
            self.event_queue.put(("idle", None))

    def _rewind_worker(self, arg):
        token = _TOOL_CONTEXT.set({"abort_evt": self.abort_event})
        try:
            result = _commands.cmd_rewind(arg, self.session,
                                          on_rewound=lambda: self.event_queue.put(("rewound",)))
            self.event_queue.put(("log", result))
        except Exception as e:
            self.event_queue.put(("error", _redact(e)))
        finally:
            _TOOL_CONTEXT.reset(token)
            self.event_queue.put(("idle", None))

    # --- event processing (main thread only) ------------------------------

    def drain_events(self):
        while True:
            try:
                event = self.event_queue.get_nowait()
            except queue.Empty:
                return
            self._process_event(event)

    def _remove_thinking(self):
        if self.transcript and self.transcript[-1]["type"] == "thinking":
            self.transcript.pop()
            self.transcript_version += 1

    def _tool_block(self, view, call_id, name=None):
        for block in reversed(view):
            if block["type"] != "tool" or block["done"]:
                continue
            if call_id is not None and block.get("id") == call_id:
                return block
            if call_id is None and (name is None or block["name"] == name):
                return block
        return None

    def _add_tool_output(self, view, call_id, text):
        block = self._tool_block(view, call_id)
        if block is not None:
            block["stream"] = (block.get("stream", "") + strip_ansi(text))[-4000:]
            self.transcript_version += 1

    def _set_tool_result(self, view, name, text, call_id=None, ok=None):
        block = self._tool_block(view, call_id, name)
        if block is not None:
            block.update(done=True, result=strip_ansi(text), ok=ok)
            self.transcript_version += 1

    def _process_event(self, event):
        kind = event[0]
        if kind == "thinking_start":
            if not (self.transcript and self.transcript[-1]["type"] == "thinking"):
                self.transcript.append({"type": "thinking"})
                self.transcript_version += 1
        elif kind == "content":
            self._remove_thinking()
            if self._assistant_block is None:
                self._assistant_block = {"type": "assistant", "text": ""}
                self.transcript.append(self._assistant_block)
            self._assistant_block["text"] += event[1]
            self._stream_chars += len(event[1])
            self._note_activity()
            self.status["thinking"] = False
            self.transcript_version += 1
        elif kind == "reasoning":
            if STATE.SHOW_REASONING:
                self._remove_thinking()
                if self._reasoning_block is None:
                    self._reasoning_block = {"type": "reasoning", "text": ""}
                    self.transcript.append(self._reasoning_block)
                self._reasoning_block["text"] += event[1]
                self.transcript_version += 1
        elif kind == "tool_call":
            self._remove_thinking()
            self._assistant_block = None
            self._reasoning_block = None
            self.transcript.append({"type": "tool", "name": event[1],
                                    "args": event[2], "done": False, "result": "",
                                    "id": event[3] if len(event) > 3 else None,
                                    "stream": ""})
            self.transcript_version += 1
        elif kind == "tool_output":
            self._note_activity()
            text = _core.workflows.filter_output(event[2]) if event[1] == "operator-shell" else event[2]
            self._add_tool_output(self.transcript, event[1], text)
        elif kind == "tool_result":
            self._set_tool_result(self.transcript, *event[1:])
        elif kind == "done":
            self._remove_thinking()
            self._assistant_block = None
            self._reasoning_block = None
            self.transcript_version += 1
        elif kind == "aborted":
            self._remove_thinking()
            self._assistant_block = None
            self._reasoning_block = None
            self.transcript.append({"type": "info", "text": "[aborted]"})
            self.transcript_version += 1
        elif kind == "error":
            self._remove_thinking()
            self._assistant_block = None
            self._reasoning_block = None
            self.transcript.append({"type": "error", "text": event[1]})
            self.transcript_version += 1
        elif kind == "log":
            # strip ANSI: log messages may embed cyan()/dim() color codes
            self.transcript.append({"type": "info", "text": strip_ansi(event[1])})
            self.transcript_version += 1
        elif kind == "rewound":
            self._replay_session()
            self.todos = []
            self._branch_cache = (0.0, "")
            _subagents._clear_finished_subagents()
        elif kind == "subagent_start":
            name, model = event[1], event[2]
            view = self._view_for(name)
            view.append({"type": "info",
                         "text": f"[{name} · {model} — subagent started]"})
            self.transcript.append({"type": "info",
                                    "text": f"[subagent '{name}' started — "
                                            f"/agents {name} to watch it]"})
            self.transcript_version += 1
        elif kind == "subagent_tool":
            name, tool, args = event[1], event[2], event[3]
            self._view_for(name).append({"type": "tool", "name": tool,
                                         "args": args, "done": False,
                                         "id": event[4] if len(event) > 4 else None,
                                         "result": "", "stream": ""})
            self.transcript_version += 1
        elif kind == "subagent_tool_output":
            self._add_tool_output(self._view_for(event[1]), *event[2:])
        elif kind == "subagent_tool_result":
            self._set_tool_result(self._view_for(event[1]), *event[2:])
        elif kind == "subagent_done":
            name, result, status = event[1], event[2], event[3]
            view = self._view_for(name)
            view.append({"type": "info", "text": f"[— {name} {status} —]"})
            view.append({"type": "assistant", "text": strip_ansi(result)})
            self.transcript.append({"type": "info",
                                    "text": f"[subagent '{name}' {status} — "
                                            f"/agents {name} to view its report]"})
            self.transcript_version += 1
        elif kind == "idle":
            self._remove_thinking()
            self._rewinding = False
            self._running_shell = False
            self.status["working"] = False
            self.status["thinking"] = False
            self.transcript_version += 1
        elif kind == "confirm":
            if self.confirm_event is None:
                self._show_confirm(event)
            else:
                self.confirm_pending.append(event)
        elif kind == "confirm_timeout":
            self._cancel_confirm(event[1])
        elif kind == "usage":
            self.status["usage"] = event[1]
        elif kind == "models_loaded":
            _, name, count, error = event
            self._pending_fetches = max(0, self._pending_fetches - 1)
            if error and self.picker is None:
                self._info(f"[model fetch @{name} failed: {error}; type a model ID manually]")
            elif not count and not error and self.picker is None:
                self._info(f"[@{name} reported no models; type a model ID manually]")
        elif kind == "all_models_loaded":
            self._pending_fetches = max(0, self._pending_fetches - 1)
        elif kind == "todos":
            self.todos = event[1] or []
            self.transcript_version += 1

    # --- rendering --------------------------------------------------------

    def _tok_rate(self):
        # Use actual API-reported completion tokens when available (accurate),
        # else fall back to streamed char count / 4 (approximate).
        usage = self.status.get("usage") or {}
        completion = usage.get("completion_tokens", 0)
        if completion > 0 and self._stream_start:
            elapsed = time.time() - self._stream_start
            if elapsed > 0.1:
                return completion / elapsed
        elapsed = time.time() - self._stream_start
        if elapsed <= 0:
            return 0.0
        return (self._stream_chars / 4) / elapsed

    def _last_activity(self) -> float:
        """Timestamp of last meaningful activity (content, tool output, or event)."""
        return getattr(self, "_last_activity_ts", self._stream_start)

    def _note_activity(self):
        self._last_activity_ts = time.time()

    def _transcript_lines(self, width):
        blocks = self.views.get(self.view) or self.transcript
        thinking = bool(blocks) and blocks[-1]["type"] == "thinking"
        if (not thinking and self._lines_cache is not None
                and self._cache_version == self.transcript_version
                and self._cache_width == width):
            return self._lines_cache
        lines = []
        for block in blocks:
            lines.extend(self._block_lines(block, width))
        if not thinking:  # don't cache animated frames
            self._lines_cache = lines
            self._cache_version = self.transcript_version
            self._cache_width = width
        return lines

    def _viewport_lines(self, width, scroll_offset, height):
        """Return (visible_lines, total_lines), flattening only the viewport."""
        blocks = self.views.get(self.view) or self.transcript
        rendered = [(block, self._block_lines(block, width)) for block in blocks]
        total = sum(len(lines) for _, lines in rendered)
        max_scroll = max(0, total - height)
        self.scroll_offset = min(scroll_offset, max_scroll)
        start = max_scroll - self.scroll_offset
        end = start + height
        out, pos = [], 0
        for _, lines in rendered:
            next_pos = pos + len(lines)
            if next_pos > start and pos < end:
                out.extend(lines[max(0, start - pos):min(len(lines), end - pos)])
            pos = next_pos
            if pos >= end:
                break
        return out, total

    def _git_branch_badge(self) -> str:
        now = time.monotonic()
        if now - self._branch_cache[0] < 5.0:
            return self._branch_cache[1]
        badge = ""
        try:
            r = _sessions._git(["rev-parse", "--abbrev-ref", "HEAD"], STATE.CWD)
            if r.returncode == 0 and r.stdout.strip():
                br = r.stdout.strip()
                st = _sessions._git(["status", "--porcelain"], STATE.CWD)
                dirty = "*" if (st.returncode == 0 and st.stdout.strip()) else ""
                badge = f"⎇ {br}{dirty}"
        except Exception:
            pass
        self._branch_cache = (now, badge)
        return badge

    def _ctx_bar(self, pct: int, width: int = 8) -> tuple:
        filled = max(0, min(width, round(width * pct / 100)))
        bar = "█" * filled + "░" * (width - filled)
        color = (TUI_THEME["red"] if pct >= 85 else
                 TUI_THEME["yellow"] if pct >= 65 else TUI_THEME["green"])
        return bar, color

    def _block_lines(self, block, width):
        if block["type"] == "thinking" or (block["type"] == "tool" and not block.get("done")):
            return self._block_lines_uncached(block, width)
        signature = (self.expand_tools,) + tuple(
            block.get(k) for k in ("type", "name", "text", "args", "result", "stream", "done", "ok"))
        cached = block.get("_lines")
        if cached is not None and cached[0] == width and cached[1] == signature:
            return cached[2]
        lines = self._block_lines_uncached(block, width)
        block["_lines"] = (width, signature, lines)
        return lines

    def _render_tool_diff_lines(self, text: str, width: int, limit: int) -> list:
        out = []
        raw = text.splitlines()
        shown = raw[:limit]
        if self.expand_tools and width >= 110:
            out.extend(split_diff(shown, width))
            shown = []
        for ln in shown:
            if ln.startswith("+++") or ln.startswith("---"):
                st = _sgr(fg=TUI_THEME["second"], bold=True)
            elif ln.startswith("@@"):
                st = _sgr(fg=TUI_THEME["accent"])
            elif ln.startswith("+"):
                st = _sgr(fg=TUI_THEME["green"])
            elif ln.startswith("-"):
                st = _sgr(fg=TUI_THEME["red"])
            else:
                st = _sgr(fg=TUI_THEME["second"])
            out.append([(f"  {ln[:max(1, width - 2)]}", st)])
        if len(raw) > limit:
            out.append([(f"  … {len(raw) - limit} more lines (Ctrl-O to {'collapse' if self.expand_tools else 'expand'})",
                         _sgr(fg=TUI_THEME["tert"], italic=True))])
        return out

    def _block_lines_uncached(self, block, width):
        fg = _sgr()
        dim = _sgr(fg=TUI_THEME["second"])
        dim_it = _sgr(fg=TUI_THEME["tert"], italic=True)
        bar_accent = _sgr(fg=TUI_THEME["accent"])
        bar_dim = _sgr(fg=TUI_THEME["tert"])
        t = block["type"]
        out = []
        if t == "user":
            out.append([(" you ", _sgr(fg=TUI_THEME["accent"], bg=TUI_THEME["chip"], bold=True))])
            for ln in wrap_text(block["text"], max(4, width - 2)):
                out.append([("▎ ", bar_accent), (ln, fg)])
            out.append([])
        elif t == "assistant":
            if _has_markdown(block["text"]):
                # markdown subset renderer: styled segments per line, cached
                # per (width, len) so only the streaming block re-parses
                cached = block.get("_md")
                if (cached is None or cached[0] != width
                        or cached[1] != len(block["text"])):
                    rendered = [[(txt, _md_style(k) or fg)
                                 for txt, k in ln]
                                for ln in markdown_lines(block["text"], width)]
                    block["_md"] = (width, len(block["text"]), rendered)
                else:
                    rendered = cached[2]
                out.extend(rendered)
                out.append([])
            else:
                for ln in wrap_text(block["text"], width):
                    out.append([(ln, fg)])
                out.append([])
        elif t == "reasoning":
            out.append([("▎ thinking", _sgr(fg=TUI_THEME["purple"], italic=True))])
            for ln in wrap_text(block["text"], max(4, width - 2)):
                out.append([("▎ ", bar_dim), (ln, dim_it)])
            out.append([])
        elif t == "tool":
            done = bool(block.get("done"))
            res = block.get("result") or ""
            ok = block.get("ok")
            is_err = done and (not ok if ok is not None else res.startswith("ERROR:"))
            if not done:
                icon = "•" if self.low_bandwidth else SPINNER[int(time.time() * 8) % len(SPINNER)]
                icon_st = _sgr(fg=TUI_THEME["accent"], bg=TUI_THEME["chip"], bold=True)
            elif is_err:
                icon = "✗"
                icon_st = _sgr(fg=TUI_THEME["red"], bg=TUI_THEME["chip"], bold=True)
            else:
                icon = "✓"
                icon_st = _sgr(fg=TUI_THEME["green"], bg=TUI_THEME["chip"], bold=True)
            chip_st = _sgr(fg=TUI_THEME["second"], bg=TUI_THEME["chip"])
            args = block.get("args", "")
            tail_s = f"  {args[:80]} " if args else " "
            out.append([(f" {icon} ", icon_st), (f"{block['name']}{tail_s}", chip_st)])
            if done and res:
                if "\n@@ " in res or "\n--- " in res:
                    first, _, rest = res.partition("\n")
                    out.append([(f"  ↳ {first[:max(1, width - 4)]}",
                                 _sgr(fg=TUI_THEME["red"]) if is_err else dim)])
                    out.extend(self._render_tool_diff_lines(rest, width, 40 if self.expand_tools else 10))
                else:
                    raw_lines = res.splitlines()
                    limit = 24 if self.expand_tools else 1
                    for i, ln in enumerate(raw_lines[:limit]):
                        pfx = "  ↳ " if i == 0 else "    "
                        st = _sgr(fg=TUI_THEME["red"]) if is_err else dim
                        out.append([(f"{pfx}{ln[:max(1, width - 4)]}", st)])
                    if len(raw_lines) > limit:
                        out.append([(f"    … {len(raw_lines) - limit} more lines (Ctrl-O to {'collapse' if self.expand_tools else 'expand'})",
                                     _sgr(fg=TUI_THEME["tert"], italic=True))])
            elif block.get("stream"):
                last = block["stream"].split("\n")[-1][:max(1, width - 4)]
                out.append([(f"  ↳ {last}", dim)])
            out.append([])
        elif t == "thinking":
            frame = int(time.time() * 8) % len(SPINNER)
            icon = "•" if self.low_bandwidth else SPINNER[frame]
            out.append([(f" {icon} Thinking", dim_it)])
        elif t == "error":
            out.append([(block["text"], _sgr(fg=TUI_THEME["red"]))])
            out.append([])
        elif t == "info":
            out.append([(block["text"], dim)])
        return out

    def _render_welcome(self, frame, y0, height, x0, width):
        """Clean empty-state card shown until the first turn."""
        if height < 6:
            return
        hdr_model = STATE.MODEL if STATE.MODEL.startswith("@") else f"@{STATE.ACTIVE_PROVIDER} · {STATE.MODEL}"
        branch = self._git_branch_badge()
        card = [
            (f"indiecode v{__version__}  ·  indiecode.ai", _sgr(fg=TUI_THEME["accent"], bold=True)),
            (f"model: {hdr_model}  ({ _commands._fmt_ctx(STATE.CONTEXT_TOKENS) } ctx)"
             + (f"  ·  {branch}" if branch else ""), _sgr(fg=TUI_THEME["fg"])),
            ("", _sgr()),
            ("Ctrl-P  providers & models    /effort  thinking level    /mode  plan·edit·yolo",
             _sgr(fg=TUI_THEME["second"])),
            ("Ctrl-K  command palette      Ctrl-F  files            Ctrl-R  history",
             _sgr(fg=TUI_THEME["second"])),
            ("Ctrl-T  workspace status      Ctrl-G  open $EDITOR     Alt-Enter newline",
             _sgr(fg=TUI_THEME["tert"])),
        ]
        cy = y0 + max(0, (height - len(card)) // 3)
        for text, st in card:
            if cy >= y0 + height:
                break
            shown = _trunc_disp(text, width)
            cx = x0 + max(0, (width - _disp_width(shown)) // 2)
            frame.text(cx, cy, shown, st)
            cy += 1

    def _input_lines_count(self, width: int) -> int:
        if "\n" not in self.input_buffer:
            return 1
        return max(1, min(5, self.input_buffer.count("\n") + 1))

    def render(self, term):
        cols, rows = term.size()
        now = time.monotonic()
        resizing = self._frame_cols != cols or self._frame_rows != rows
        if (self.low_bandwidth and self.status["working"] and not (resizing or self._paint_requested)
                and now - self._last_paint < 0.25):
            return
        self._last_paint = now
        self._paint_requested = False
        if self._frame is None or self._frame_cols != cols or self._frame_rows != rows:
            self._frame = Frame(cols, rows)
            self._frame_cols = cols
            self._frame_rows = rows
            # force a full repaint so stale cells from the old size are erased
            self._frame._prev = None
        frame = self._frame
        frame.clear()
        margin = 2
        width = max(10, cols - 2 * margin)
        footer_y = rows - 1
        in_h = self._input_lines_count(width)
        input_y = max(5, footer_y - 1 - in_h)
        active_todos = [t for t in self.todos if t.get("status") != "done"]
        todo_h = 1 if (active_todos and input_y - 5 >= 2) else 0
        transcript_y = 3
        transcript_h = max(1, input_y - 1 - todo_h - transcript_y)
        # header
        x = margin
        x = frame.text(x, 1, " indiecode ",
                       _sgr(fg=TUI_THEME["bg"], bg=TUI_THEME["accent"], bold=True))
        hdr_model = STATE.MODEL if STATE.MODEL.startswith("@") else f"@{STATE.ACTIVE_PROVIDER} · {STATE.MODEL}"
        frame.text(x + 1, 1, hdr_model, _sgr(fg=TUI_THEME["second"]))
        branch = self._git_branch_badge()
        if branch and len(branch) + 2 < width:
            frame.text(cols - margin - _disp_width(branch), 1, branch,
                       _sgr(fg=TUI_THEME["yellow"]))
        frame.text(margin, 2, "─" * width, _sgr(fg=TUI_THEME["thumb"]))
        # transcript (scrollable) or welcome card when empty
        blocks = self.views.get(self.view) or self.transcript
        if not blocks and self.view == "main":
            self._render_welcome(frame, transcript_y, transcript_h, margin, width)
        else:
            lines, total = self._viewport_lines(width, self.scroll_offset, transcript_h)
            y = transcript_y
            for line in lines:
                cx = margin
                for text, style in line:
                    cx = frame.text(cx, y, text, style)
                    if cx >= margin + width:
                        break
                y += 1
            if self.scroll_offset > 0:
                frame.text(cols - margin - 8, transcript_y, f" ↑{self.scroll_offset} ",
                           _sgr(fg=TUI_THEME["bg"], bg=TUI_THEME["chip"]))
        # pinned live todo bar (when agent has active tasks)
        if todo_h:
            done_n = sum(1 for t in self.todos if t.get("status") == "done")
            cur = next((t for t in active_todos if t.get("status") == "in_progress"), active_todos[0])
            bar_txt = f" ☑ {done_n}/{len(self.todos)} · ▸ {cur['content']}"
            frame.text(margin, input_y - 2, bar_txt[:width],
                       _sgr(fg=TUI_THEME["yellow"], bg=TUI_THEME["raised"]))
        # input strip (with pi-style inline working spinner in the top border)
        self._render_input_separator(frame, margin, input_y - 1, width)
        self._render_input(frame, input_y, margin, width, in_h)
        # slash-command / @file dropdown (overlays the transcript, above the input)
        items = self.menu_items()
        if items:
            self._render_menu(frame, items, margin, width, input_y - todo_h)
        # separator below the input, then footer
        frame.text(margin, input_y + in_h, "─" * width, _sgr(fg=TUI_THEME["thumb"]))
        self._render_footer(frame, footer_y, margin, width)
        # confirmation overlay / interactive provider & model picker
        if self.confirm_prompt is not None:
            self._render_confirm(frame, cols, rows)
        elif self.picker is not None:
            self._render_picker(frame, cols, rows)
        elif self.panel is not None:
            self.panel.render(frame)
        sys.stdout.write(frame.render())
        sys.stdout.flush()

    def _render_input_separator(self, frame, x0, y, width):
        line_st = _sgr(fg=TUI_THEME["thumb"])
        if not self.status["working"] or width < 18:
            frame.text(x0, y, "─" * width, line_st)
            return
        sp = "•" if self.low_bandwidth else SPINNER[int(time.time() * 8) % len(SPINNER)]
        active_tool = None
        for blk in reversed(self.transcript[-6:]):
            if blk.get("type") == "tool" and not blk.get("done"):
                active_tool = blk.get("name")
                break
        if active_tool:
            verb = f"working · {active_tool}"
        elif self.status["thinking"]:
            verb = "working · thinking"
        else:
            verb = "working"
        elapsed = max(0, int(time.time() - self._last_activity())) if self._stream_start else 0
        tail = f" ({elapsed}s idle)" if elapsed >= 1 else ""
        badge = f" {sp} {verb}{tail} "
        bw = _disp_width(badge)
        if bw + 4 >= width:
            frame.text(x0, y, "─" * width, line_st)
            return
        cx = frame.text(x0, y, "──", line_st)
        sp_st = _sgr(fg=TUI_THEME["purple"] if self.status["thinking"] else TUI_THEME["accent"], bold=True)
        cx = frame.text(cx, y, f" {sp} ", sp_st)
        cx = frame.text(cx, y, f"{verb}{tail} ", _sgr(fg=TUI_THEME["second"]))
        rem = max(0, (x0 + width) - cx)
        if rem:
            frame.text(cx, y, "─" * rem, line_st)

    def _cached_tokens(self) -> int:
        msgs = self.session.messages
        n = len(msgs)
        last_len = len(str(msgs[-1].get("content") or "")) if n else 0
        c_n, c_len, c_tok = self._tok_est_cache
        if c_n == n and c_len == last_len:
            return c_tok
        tok = _core.estimate_tokens(msgs)
        self._tok_est_cache = (n, last_len, tok)
        return tok

    def _render_input(self, frame, y, x0, width, height=1):
        avail = max(1, width - 2)
        text = self.input_buffer
        key_start = _commands._provider_key_start(text)
        if key_start is not None:
            text = text[:key_start] + re.sub(r"[^\n]", "*", text[key_start:])
        cursor = max(0, min(self.input_cursor, len(text)))
        if not text:
            frame.text(x0, y, "› ", _sgr(fg=TUI_THEME["accent"], bold=True))
            frame.set(x0 + 2, y, " ", _sgr(reverse=True))
            if not self.status["working"] and avail > 6:
                ph = "Ask anything · / commands · @ files · Ctrl-P models"
                frame.text(x0 + 3, y, ph[:avail - 1], _sgr(fg=TUI_THEME["tert"]))
            return
        if height == 1 and "\n" not in text:
            frame.text(x0, y, "› ", _sgr(fg=TUI_THEME["accent"], bold=True))
            start = 0
            if _disp_width(text[:cursor]) >= avail:
                used = 0
                for i in range(cursor - 1, -1, -1):
                    cw = _ch_width(text[i])
                    if used + cw >= avail:
                        break
                    used += cw
                    start = i
            visible = ""
            used = 0
            for ch in text[start:]:
                cw = _ch_width(ch)
                if used + cw > avail:
                    break
                visible += ch
                used += cw
            frame.text(x0 + 2, y, visible, _sgr())
            cursor_x = x0 + 2 + _disp_width(text[start:cursor])
            if cursor_x < x0 + width:
                under = text[cursor] if cursor < len(text) and start <= cursor < start + len(visible) else " "
                frame.set(cursor_x, y, under, _sgr(reverse=True))
            return
        # Multi-line composer view
        raw_lines = text.split("\n")
        cur_line = text[:cursor].count("\n")
        cur_col = cursor - (text.rfind("\n", 0, cursor) + 1)
        win_start = max(0, cur_line - height + 1)
        for i in range(height):
            li = win_start + i
            if li >= len(raw_lines):
                break
            pfx = "› " if li == 0 else "· "
            frame.text(x0, y + i, pfx, _sgr(fg=TUI_THEME["accent"], bold=(li == 0)))
            ln = raw_lines[li]
            frame.text(x0 + 2, y + i, ln[:avail], _sgr())
            if li == cur_line:
                cx = x0 + 2 + min(avail - 1, _disp_width(ln[:cur_col]))
                under = ln[cur_col] if cur_col < len(ln) else " "
                frame.set(cx, y + i, under, _sgr(reverse=True))

    def _render_footer(self, frame, y, x0, width):
        mode = STATE.PERMISSIONS.get("mode", STATE.MODE)
        mode_color = {"plan": TUI_THEME["yellow"], "edit": TUI_THEME["green"],
                      "yolo": TUI_THEME["red"]}.get(mode, TUI_THEME["fg"])
        used = self._cached_tokens()
        pct = round(100 * used / STATE.CONTEXT_TOKENS) if STATE.CONTEXT_TOKENS else 0
        bar, bar_color = self._ctx_bar(pct)
        cwd = str(STATE.CWD)
        home = str(Path.home())
        if cwd.startswith(home):
            cwd = "~" + cwd[len(home):] or "~"
        segs = [(f" {mode} ", _sgr(fg=mode_color, bold=True)),
                (f" {bar} ", _sgr(fg=bar_color)),
                (f"{pct}% ({_commands._fmt_ctx(STATE.CONTEXT_TOKENS)})", _sgr(fg=TUI_THEME["second"])),
                (f" · 📁 {cwd}", _sgr(fg=TUI_THEME["second"]))]
        if len(self.tabs) > 1:
            current = Path(str(self.session.path)).stem
            badges = " ".join(f"[{i}]" if stem == current else str(i)
                              for i, stem in enumerate(self.tabs, 1))
            segs.insert(1, (f" Alt {badges} ", _sgr(fg=TUI_THEME["accent"])))
        if self.status["working"]:
            segs.append((f" · {self._tok_rate():.0f} tok/s",
                         _sgr(fg=TUI_THEME["second"])))
        usage = self.status.get("usage") or {}
        if usage.get("requests"):
            label = f" · API {usage.get('total_tokens', 0)} tok"
            if usage.get("cost_usd") is not None:
                label += f" · ${usage['cost_usd']:.4f}"
            segs.append((label, _sgr(fg=TUI_THEME["second"])))
        if self.status["thinking"]:
            eff = f" ({STATE.REASONING_EFFORT})" if STATE.REASONING_EFFORT else ""
            segs.append((f" · ✻ thinking{eff}", _sgr(fg=TUI_THEME["purple"], italic=True)))
        elif STATE.REASONING_EFFORT:
            segs.append((f" · effort:{STATE.REASONING_EFFORT}", _sgr(fg=TUI_THEME["purple"])))
        elif STATE.SHOW_REASONING:
            segs.append((" · think:on · effort:default", _sgr(fg=TUI_THEME["second"])))
        if STATE.CODEMODE == "only":
            segs.append((" · codemode:only", _sgr(fg=TUI_THEME["accent"])))
        if self._yolo_armed:
            segs.append((" · ⚠ Shift-Tab again for YOLO (any key cancels)",
                         _sgr(fg=TUI_THEME["yellow"], bold=True)))
        elif self._ctrl_c_ts and (time.monotonic() - self._ctrl_c_ts) <= 1.5:
            segs.append((" · Press Ctrl-C again to exit",
                         _sgr(fg=TUI_THEME["yellow"], bold=True)))
        elif self._ctrl_c_ts:
            self._ctrl_c_ts = 0.0
        if self.view != "main":
            with STATE.SUBAGENT_REGISTRY_LOCK:
                e = STATE.SUBAGENT_REGISTRY.get(self.view)
                badge = f"{self.view} · {e.get('status', '?')} r{e.get('rounds', 0)}" if e else self.view
            segs.append((f" · 👤 {badge} (/agents main)",
                         _sgr(fg=TUI_THEME["accent"], bold=True)))
        x = x0
        for text, style in segs:
            x = frame.text(x, y, text, style)

    def _render_confirm(self, frame, cols, rows):
        prompt = self.confirm_prompt or ""
        inner_w = min(max(max((_disp_width(l) for l in prompt.splitlines()), default=0), 24),
                      max(10, cols - 12))
        lines = wrap_text(prompt, inner_w)
        max_lines = max(1, rows - 6)
        if len(lines) > max_lines:
            hidden = len(lines) - max_lines + 1
            lines = lines[:max_lines - 1] + [f"[… {hidden} more diff lines]"]
        box_w = inner_w + 4
        box_h = len(lines) + 4
        bx = max(0, (cols - box_w) // 2)
        by = max(0, (rows - box_h) // 2)
        raised = _sgr(bg=TUI_THEME["raised"])
        frame.fill(bx, by, box_w, box_h, raised)
        border = _sgr(fg=TUI_THEME["accent"], bg=TUI_THEME["raised"])
        frame.text(bx, by, "┌" + "─" * (box_w - 2) + "┐", border)
        frame.text(bx, by + box_h - 1, "└" + "─" * (box_w - 2) + "┘", border)
        for i in range(1, box_h - 1):
            frame.set(bx, by + i, "│", border)
            frame.set(bx + box_w - 1, by + i, "│", border)
        y = by + 1
        for ln in lines:
            frame.text(bx + 2, y, ln, raised)
            y += 1
        buttons = " [y]es / [n]o / [a]lways " if "[a]lways" in prompt else " [y]es / [n]o "
        frame.text(bx + 2, y, buttons,
                   _sgr(fg=TUI_THEME["yellow"], bg=TUI_THEME["raised"], bold=True))

    # --- input ------------------------------------------------------------

    def _info(self, text):
        for line in str(text).split("\n"):
            self.transcript.append({"type": "info", "text": line})
        self.transcript_version += 1

    def _run_command(self, cmd_line):
        cmd, *args = cmd_line.split(maxsplit=1)
        arg = args[0].strip() if args else ""
        if self.status["working"] and cmd in ("/compact", "/init", "/new", "/branch", "/rewind", "/shell",
                                               "/model", "/models", "/providers"):
            # these mutate session.messages / call the model on the main
            # thread — never run them while the worker is mid-turn
            self._info("[busy: wait for the current turn to finish]")
            return None
        if (self.status["working"] and cmd == "/sessions" and arg
                and arg.split()[0] not in ("gc", "search", "export", "pick")):
            self._info("[busy: cannot switch sessions during a turn]")
            return None
        if self.status["working"] and cmd == "/trust" and re.match(r"revoke(?:\s|$)", arg, re.I):
            self._info("[busy: wait for the current turn to finish]")
            return None
        if cmd == "/quit":
            if self._rewinding:
                self._info("[busy: wait for rewind to finish]")
                return None
            return "quit"
        if cmd == "/shell" and arg:
            self.pending_message = ("shell", arg)
            return None
        if cmd == "/bandwidth":
            if arg in ("low", "normal"):
                self.low_bandwidth = arg == "low"
            self._info(f"Bandwidth: {'low' if self.low_bandwidth else 'normal'} (/bandwidth low|normal)")
            return None
        panel = {"/palette": "palette", "/files": "files", "/history": "history",
                 "/status": "status", "/context": "context"}.get(cmd)
        if panel or (cmd == "/sessions" and (arg == "pick" or arg.startswith("pick "))):
            self._open_panel(panel or "sessions", arg if panel else arg[4:].lstrip())
            return None
        if cmd == "/rewind" and {"hard", "--full"}.intersection(arg.split()):
            self._rewinding = self.status["working"] = True
            self._stream_start = time.time()
            self._note_activity()
            self.abort_event.clear()
            threading.Thread(target=self._rewind_worker, args=(arg,), daemon=True).start()
            return None
        if cmd in ("/providers", "/models", "/model") and arg == "pick":
            self.open_picker("providers" if cmd == "/providers" else "models")
            return None
        if cmd == "/paste":
            self._attach_clipboard_image()
            return None
        if cmd == "/agents":
            # TUI: an argument switches views directly (the dropdown offers
            # the same names dynamically); no argument prints the table
            if arg:
                if arg == "main" or arg in self.views:
                    self.switch_view(arg if arg != "main" else "main")
                    self._info(f"view → {arg}")
                else:
                    self._info(f"no subagent view '{arg}' (see /agents)")
                return None
            return _commands.handle_command(cmd_line, self.session, say=self._info)
        # everything else (/mode /think /trust /about /models /model
        # /providers /perms /agents /changes /compact /init) goes through
        # the shared dispatcher
        result = _commands.handle_command(cmd_line, self.session, say=self._info)
        if result and result[0] in ("resume", "new", "branch"):
            self._replace_session(result[1], result[0])
            return None
        if result and result[0] == "prompt":
            if self.status["working"] and not (self._rewinding or self._running_shell):
                self.steering_queue.put(result[1])
                self._info(f"[queued: {result[1][:60]}]")
            else:
                self.pending_message = result[1]
            return None
        return result

    def wait_for_key(self, timeout):
        if timeout is not None and self.low_bandwidth:
            timeout = max(0.125, timeout)
        return read_key(timeout)

    def _open_panel(self, kind, query="", *, force=False):
        if kind == "palette":
            title = "Command palette"
            rows = [(command, details[0], command) for command, details in sorted(_commands.COMMAND_SPECS.items())]
            rows += [(command, info["description"], command) for command, info in
                     sorted(_commands.discover_custom_commands().items())]
        elif kind == "files":
            title = "Workspace files"
            rows = [(path, size, path) for path, size in _commands._cached_repo_files(query.startswith("."), force=force)
                    if _commands._file_reference(path) is not None]
        elif kind == "history":
            title = "Prompt history"
            rows = [(prompt.replace("\n", " ↵ "), "", prompt) for prompt in reversed(self.history)]
        elif kind == "sessions":
            title = "Saved sessions"
            try:
                paths = _sessions.list_sessions()[-100:]
            except OSError as exc:
                self._info(_redact(exc))
                paths = []
            rows = [(path.stem, "current" if path == self.session.path else "", path.stem)
                    for path in reversed(paths)]
        else:
            title = "Workspace status" if kind == "status" else "Context and usage"
            if kind == "status" and force:
                self._branch_cache = (0.0, "")
            report = _commands.status_report(self.session) if kind == "status" else _commands.context_report(self.session)
            if kind == "status" and (branch := self._git_branch_badge()):
                report.insert(1, branch)
            rows = [(line, "", None) for line in report]
        self.panel = Panel(kind, title, rows, query)

    def _set_composer(self, text, cursor=None):
        self.input_buffer = text
        self.input_cursor = len(text) if cursor is None else cursor
        self.menu_index = 0
        self.menu_dismissed = True

    def _handle_panel_key(self, key):
        panel = self.panel
        if key in (("escape",), ("ctrl", "c")):
            self.panel = None
        elif key in (("up",), ("down",), ("pageup",), ("pagedown",)):
            panel.move({"up": -1, "down": 1, "pageup": -8, "pagedown": 8}[key[0]])
        elif key[0] == "wheel":
            panel.move(-3 if key[1] == "up" else 3)
        elif key == ("ctrl", "r") and panel.kind in ("files", "sessions", "status", "context"):
            self._open_panel(panel.kind, panel.query, force=True)
        elif key == ("enter",):
            value = panel.selected()
            if panel.kind in ("context", "status"):
                self.panel = None
            elif value is not None:
                self.panel = None
                if panel.kind == "sessions":
                    return self._run_command(f"/sessions {value}")
                if panel.kind == "files":
                    reference = _commands._file_reference(value)
                    before = self.input_buffer[:self.input_cursor]
                    after = self.input_buffer[self.input_cursor:]
                    insert = (" " if before and not before[-1].isspace() else "") + reference
                    self._set_composer(before + insert + after, len(before + insert))
                elif panel.kind == "palette":
                    self._set_composer(value + " ")
                else:
                    self._set_composer(value)
        elif key == ("backspace",) or key == ("ctrl", "u") or key[0] in ("char", "paste"):
            query = panel.query
            if key == ("backspace",):
                query = query[:-1]
            elif key == ("ctrl", "u"):
                query = ""
            else:
                query += "".join(char for char in key[1][:256] if char.isprintable())
            if panel.kind == "files" and query.startswith(".") != panel.query.startswith("."):
                self._open_panel(panel.kind, query)
            else:
                panel.query, panel.index = query[:256], 0
        return None

    # --- interactive provider / model picker ------------------------------

    def _fetch_provider_async(self, name: str, force: bool = True):
        self._pending_fetches += 1
        def fetch():
            models, error = _providers.fetch_models_detail(name, force=force)
            self.event_queue.put(("models_loaded", name, len(models), error))
        threading.Thread(target=fetch, daemon=True).start()

    def _fetch_all_async(self, force: bool = False):
        self._pending_fetches += 1
        def fetch():
            _providers.fetch_all_models(force=force)
            self.event_queue.put(("all_models_loaded",))
        threading.Thread(target=fetch, daemon=True).start()

    def open_picker(self, tab: str = "models", provider_filter: str | None = None):
        if self.status["working"]:
            self._info("[busy: wait for the current turn to finish]")
            return
        self.picker = {"tab": tab, "query": "", "index": 0, "provider": provider_filter}
        self.menu_dismissed = True
        if tab == "models":
            if provider_filter:
                if provider_filter not in STATE._MODELS_CACHE or not STATE._MODELS_CACHE[provider_filter][1]:
                    self._fetch_provider_async(provider_filter, force=True)
            else:
                # Warm cache for ready providers asynchronously without blocking UI
                if any(_providers._provider_usable(n) and n not in STATE._MODELS_CACHE for n in STATE.PROVIDERS):
                    self._fetch_all_async(force=False)

    def _picker_items(self) -> list:
        """Returns [(value, label, meta, badge_kind)] for the active picker tab."""
        if not self.picker:
            return []
        tab = self.picker["tab"]
        q = self.picker["query"].strip().lower()
        pfilter = self.picker.get("provider")
        rows = []
        if tab == "providers":
            ordered = []
            for name, cfg in STATE.PROVIDERS.items():
                rank = (0 if name == STATE.ACTIVE_PROVIDER else
                        1 if cfg.get("default") else
                        2 if _commands._provider_has_key(cfg) else 3, name)
                ordered.append((rank, name, cfg))
            ordered.sort(key=lambda r: r[0])
            for _, name, cfg in ordered:
                dot = "● " if name == STATE.ACTIVE_PROVIDER else ("★ " if cfg.get("default") else "  ")
                label = f"{dot}@{name}"
                meta = _commands._provider_badge(name, cfg)
                kind = "active" if name == STATE.ACTIVE_PROVIDER else ("ready" if _commands._provider_has_key(cfg) else "dim")
                if not q or q in name.lower() or q in meta.lower():
                    rows.append((name, label, meta, kind))
        else:
            active_bare = STATE.MODEL.partition(":")[2] if STATE.MODEL.startswith("@") else STATE.MODEL
            # Named routes first when not filtered to a single provider
            if not pfilter:
                for rname, target in sorted(STATE.MODEL_ROUTES.items()):
                    label = f"  {rname}"
                    meta = f"route → {target}"
                    if not q or q in rname.lower() or q in target.lower():
                        rows.append((rname, label, meta, "route"))
            prov_names = [pfilter] if pfilter and pfilter in STATE.PROVIDERS else sorted(
                STATE.PROVIDERS, key=lambda n: (0 if n == STATE.ACTIVE_PROVIDER else 1, n))
            for pname in prov_names:
                cached = STATE._MODELS_CACHE.get(pname, (0, []))[1]
                for mid, ctx in cached:
                    ref = f"@{pname}:{mid}"
                    is_cur = (pname == STATE.ACTIVE_PROVIDER and mid == active_bare) or STATE.MODEL == ref
                    dot = "● " if is_cur else "  "
                    ctx_s = _commands._fmt_ctx(ctx)
                    label = f"{dot}{mid}" if pfilter else f"{dot}@{pname}:{mid}"
                    meta = f"ctx {ctx_s}" + (" · active" if is_cur else "")
                    if not q or q in mid.lower() or q in pname.lower() or q in ref.lower():
                        rows.append((ref, label, meta, "active" if is_cur else "ready"))
        return rows

    def _render_picker(self, frame, cols, rows):
        p = self.picker
        items = self._picker_items()
        box_w = min(max(50, cols - 8), max(20, cols - 4))
        max_rows = max(4, min(14, rows - 10))
        box_h = max_rows + 6
        bx = max(0, (cols - box_w) // 2)
        by = max(0, (rows - box_h) // 2)
        inner_w = box_w - 4
        raised = _sgr(bg=TUI_THEME["raised"])
        border = _sgr(fg=TUI_THEME["accent"], bg=TUI_THEME["raised"])
        frame.fill(bx, by, box_w, box_h, raised)
        frame.text(bx, by, "┌" + "─" * (box_w - 2) + "┐", border)
        frame.text(bx, by + box_h - 1, "└" + "─" * (box_w - 2) + "┘", border)
        for i in range(1, box_h - 1):
            frame.set(bx, by + i, "│", border)
            frame.set(bx + box_w - 1, by + i, "│", border)
        # Tab header
        tab = p["tab"]
        t_prov = _sgr(fg=TUI_THEME["bg"], bg=TUI_THEME["accent"], bold=True) if tab == "providers" else _sgr(fg=TUI_THEME["second"], bg=TUI_THEME["raised"])
        t_mod = _sgr(fg=TUI_THEME["bg"], bg=TUI_THEME["accent"], bold=True) if tab == "models" else _sgr(fg=TUI_THEME["second"], bg=TUI_THEME["raised"])
        hx = frame.text(bx + 2, by + 1, " Providers ", t_prov)
        hx = frame.text(hx + 1, by + 1, " Models ", t_mod)
        if p.get("provider"):
            hx = frame.text(hx + 1, by + 1, f"@{p['provider']}", _sgr(fg=TUI_THEME["yellow"], bg=TUI_THEME["raised"], bold=True))
        if self._pending_fetches > 0:
            sp = SPINNER[int(time.time() * 8) % len(SPINNER)]
            frame.text(bx + box_w - 14, by + 1, f"{sp} fetching…", _sgr(fg=TUI_THEME["purple"], bg=TUI_THEME["raised"]))
        # Filter bar
        q_txt = p["query"]
        frame.text(bx + 2, by + 2, f"Filter: {q_txt}_"[:inner_w],
                   _sgr(fg=TUI_THEME["fg"], bg=TUI_THEME["raised"]))
        frame.text(bx + 2, by + 3, "─" * inner_w, _sgr(fg=TUI_THEME["thumb"], bg=TUI_THEME["raised"]))
        # Scrollable rows
        list_y = by + 4
        if not items:
            empty = "  (fetching models…)" if self._pending_fetches > 0 else "  (no matches — Ctrl-R to refresh, or Esc)"
            frame.text(bx + 2, list_y, empty[:inner_w], _sgr(fg=TUI_THEME["second"], bg=TUI_THEME["raised"]))
        else:
            idx = min(p["index"], len(items) - 1)
            p["index"] = idx
            n = min(len(items), max_rows)
            start = idx - n + 1 if idx >= n else 0
            col_w = min(max(16, max(_disp_width(items[start + j][1]) for j in range(n))), max(16, inner_w // 2))
            for i in range(n):
                row = start + i
                _, label, meta, kind = items[row]
                y = list_y + i
                if row == idx:
                    st_l = _sgr(fg=TUI_THEME["bg"], bg=TUI_THEME["accent"], bold=True)
                    st_m = _sgr(fg=TUI_THEME["bg"], bg=TUI_THEME["accent"])
                    frame.fill(bx + 2, y, inner_w, 1, st_m)
                    pfx = "❯ "
                else:
                    fg_c = (TUI_THEME["accent"] if kind == "active" else
                            TUI_THEME["yellow"] if kind == "route" else
                            TUI_THEME["tert"] if kind == "dim" else TUI_THEME["fg"])
                    st_l = _sgr(fg=fg_c, bg=TUI_THEME["raised"], bold=(kind == "active"))
                    st_m = _sgr(fg=TUI_THEME["second"], bg=TUI_THEME["raised"])
                    pfx = "  "
                x = frame.text(bx + 2, y, pfx + _pad_disp(label, col_w), st_l)
                rem = max(0, (bx + 2 + inner_w) - x - 1)
                if rem > 0:
                    frame.text(x + 1, y, _trunc_disp(meta, rem), st_m)
        # Footer hints
        count_s = f"{len(items)} items"
        hint = f"Tab switch · ↑↓ move · Enter select · Ctrl-R refresh · Esc close  ({count_s})"
        frame.text(bx + 2, by + box_h - 2, hint[:inner_w],
                   _sgr(fg=TUI_THEME["second"], bg=TUI_THEME["raised"]))

    def _handle_picker_key(self, key):
        p = self.picker
        if key in (("escape",), ("ctrl", "c")):
            self.picker = None
            return None
        if key == ("tab",):
            p["tab"] = "models" if p["tab"] == "providers" else "providers"
            p["provider"] = None
            p["query"] = ""
            p["index"] = 0
            if p["tab"] == "models" and any(_providers._provider_usable(n) and n not in STATE._MODELS_CACHE for n in STATE.PROVIDERS):
                self._fetch_all_async(force=False)
            return None
        if key == ("ctrl", "r"):
            if p.get("provider"):
                self._fetch_provider_async(p["provider"], force=True)
            else:
                self._fetch_all_async(force=True)
            return None
        items = self._picker_items()
        if key == ("enter",):
            if not items:
                self.picker = None
                return None
            val = items[min(p["index"], len(items) - 1)][0]
            if p["tab"] == "providers":
                out = _commands._select_provider(val)
                self._info(out.splitlines()[0])
                p["tab"] = "models"
                p["provider"] = val
                p["query"] = ""
                p["index"] = 0
                if val not in STATE._MODELS_CACHE or not STATE._MODELS_CACHE[val][1]:
                    self._fetch_provider_async(val, force=True)
            else:
                out = _commands.cmd_models(val, self.session)
                self._info(out)
                self.picker = None
            return None
        if key == ("up",):
            if items:
                p["index"] = (min(p["index"], len(items) - 1) - 1) % len(items)
        elif key == ("down",):
            if items:
                p["index"] = (p["index"] + 1) % len(items)
        elif key == ("pageup",):
            if items:
                p["index"] = max(0, p["index"] - 8)
        elif key == ("pagedown",):
            if items:
                p["index"] = min(len(items) - 1, p["index"] + 8)
        elif key[0] == "wheel":
            if items:
                delta = -3 if key[1] == "up" else 3
                p["index"] = max(0, min(len(items) - 1, p["index"] + delta))
        elif key == ("backspace",):
            p["query"] = p["query"][:-1]
            p["index"] = 0
        elif key == ("ctrl", "u"):
            p["query"] = ""
            p["index"] = 0
        elif key[0] == "char":
            p["query"] += key[1]
            p["index"] = 0
        return None

    def _load_history(self) -> list:
        hist = STATE.HARNESS_HOME / "history"
        try:
            lines = [ln.rstrip("\n") for ln in _commands._read_history_lines(hist) if ln.strip()]
            return lines[-500:]
        except OSError:
            return []

    def _record_history(self, text: str):
        text = text.strip()
        if (text and not _commands._skip_history(text)
                and (not self.history or self.history[-1] != text)):
            self.history.append(text)
            if len(self.history) > 500:
                self.history = self.history[-500:]
            try:
                hist = STATE.HARNESS_HOME / "history"
                hist.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(hist, os.O_WRONLY | os.O_CREAT | os.O_APPEND
                             | getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "a", errors="replace") as f:
                    os.fchmod(f.fileno(), 0o600)
                    f.write(text.replace("\n", " ") + "\n")
            except OSError:
                pass
        self.history_index = len(self.history)
        self._history_draft = ""

    def _history_step(self, delta: int):
        if not self.history:
            return
        if self.history_index == len(self.history):
            self._history_draft = self.input_buffer
        new_idx = max(0, min(len(self.history), self.history_index + delta))
        if new_idx == self.history_index:
            return
        self.history_index = new_idx
        self.input_buffer = (self._history_draft if new_idx == len(self.history)
                             else self.history[new_idx])
        self.input_cursor = len(self.input_buffer)
        self.menu_index = 0
        self.menu_dismissed = False

    # --- slash-command & @file dropdown -----------------------------------

    def menu_items(self):
        """Visible dropdown candidates for the current input line."""
        if (self.menu_dismissed or self.confirm_prompt is not None or self.picker is not None or self.panel is not None
                or _commands._provider_key_start(self.input_buffer) is not None):
            return []
        if self.input_buffer.startswith("/"):
            return _commands.command_menu_items(self.input_buffer)
        return _commands._at_file_menu_items(self.input_buffer, self.input_cursor)

    def _accept_menu(self, items):
        idx = min(self.menu_index, len(items) - 1)
        self.input_buffer = items[idx][0]
        # Provider-first model selection: fetch immediately and turn the
        # provider into '@provider:' so the next dropdown contains models.
        m = re.fullmatch(r"/(?:model|models) @([^:]+)", self.input_buffer)
        if m:
            name = m.group(1)
            self.input_buffer += ":"
            if name not in STATE._MODELS_CACHE or not STATE._MODELS_CACHE[name][1]:
                self._info(f"[fetching models from @{name}…]")
                self._fetch_provider_async(name, force=True)
        self.input_cursor = len(self.input_buffer)
        self.menu_index = 0  # value menu may open next (e.g. "/mode ")

    def _render_menu(self, frame, items, x0, width, input_y):
        n = min(len(items), 8)
        idx = min(self.menu_index, len(items) - 1)
        # scrolling window: the selection must always be visible — items
        # beyond the window are reachable with ↓ (wrap-around via ↑ too)
        start = idx - n + 1 if idx >= n else 0
        top = max(3, input_y - 1 - n)
        base = _sgr(bg=TUI_THEME["raised"])
        col_w = min(max(10, max((_disp_width(items[start + j][1]) for j in range(n)), default=10)),
                    max(12, width // 2))
        for i in range(n):
            row = start + i  # absolute item index (highlight must match this)
            _, label, desc = items[row]
            y = top + i
            frame.fill(x0, y, width, 1, base)
            if row == idx:
                lab = _sgr(fg=TUI_THEME["bg"], bg=TUI_THEME["accent"], bold=True)
                dsc = _sgr(fg=TUI_THEME["bg"], bg=TUI_THEME["accent"])
                marker = " ❯ "
            else:
                lab = _sgr(fg=TUI_THEME["fg"], bg=TUI_THEME["raised"], bold=True)
                dsc = _sgr(fg=TUI_THEME["second"], bg=TUI_THEME["raised"])
                marker = "   "
            x = frame.text(x0, y, marker, lab)
            x = frame.text(x, y, _pad_disp(label, col_w), lab)
            frame.text(x + 1, y, _trunc_disp(desc, max(0, width - (x - x0) - 2)), dsc)
        if len(items) > n:  # scroll position hint, chip style (like ↑N)
            hint = f" {start + 1}-{start + n}/{len(items)} "
            frame.text(x0 + width - len(hint) - 1, top - 1, hint,
                       _sgr(fg=TUI_THEME["bg"], bg=TUI_THEME["chip"]))

    def _attach_clipboard_image(self):
        path, err = _core._paste_clipboard_image()
        if path is None:
            self._info(f"[paste: {err}]")
            return
        ref = f'@"{path}" ' if " " in str(path) else f"@{path} "
        self.input_cursor = min(self.input_cursor, len(self.input_buffer))
        self.input_buffer = (self.input_buffer[:self.input_cursor] + ref
                             + self.input_buffer[self.input_cursor:])
        self.input_cursor += len(ref)
        self.menu_index = 0
        self.menu_dismissed = False
        self._info(f"[attached clipboard image: {path}]")

    def _open_external_editor(self):
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
        fd, tmp = tempfile.mkstemp(prefix="indiecode-prompt-", suffix=".md")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(self.input_buffer)
            if self._term is not None:
                self._term.teardown()
            try:
                subprocess.run(editor.split() + [tmp], check=False)
            finally:
                if self._term is not None:
                    self._term.setup()
                    if self._frame is not None:
                        self._frame._prev = None
            edited = Path(tmp).read_text(errors="replace").rstrip("\n")
            self.input_buffer = edited
            self.input_cursor = len(edited)
            self.menu_index = 0
            self.menu_dismissed = False
        except OSError as e:
            self._info(f"[editor failed: {e}]")
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _move_multiline_cursor(self, delta_line: int) -> bool:
        if "\n" not in self.input_buffer:
            return False
        lines = self.input_buffer.split("\n")
        cur = min(self.input_cursor, len(self.input_buffer))
        cur_line = self.input_buffer[:cur].count("\n")
        cur_col = cur - (self.input_buffer.rfind("\n", 0, cur) + 1)
        target_line = cur_line + delta_line
        if not (0 <= target_line < len(lines)):
            return False
        offset = sum(len(lines[i]) + 1 for i in range(target_line))
        self.input_cursor = offset + min(cur_col, len(lines[target_line]))
        return True

    def handle_key(self, key):
        """Returns 'quit' if the TUI should exit, else None."""
        self._paint_requested = True
        if self.confirm_prompt is not None:  # overlay takes priority
            if key == ("char", "y"):
                answer = "yes"
            elif key == ("char", "a") and "[a]lways" in (self.confirm_prompt or ""):
                answer = "always"
            elif key in (("char", "n"), ("escape",), ("enter",), ("ctrl", "c"), ("ctrl", "d")):
                if key == ("ctrl", "c") and self.status["working"]:
                    self.abort_event.set()
                answer = "no"
            else:
                return None
            self._finish_confirm(answer)
            return None
        if self.picker is not None:
            return self._handle_picker_key(key)
        if self.panel is not None:
            return self._handle_panel_key(key)
        # Any key other than Shift-Tab cancels armed YOLO; any key other than Ctrl-C cancels exit-confirm
        if key != ("shift_tab",):
            self._yolo_armed = False
        if key != ("ctrl", "c"):
            self._ctrl_c_ts = 0.0
        if key[0] == "alt" and isinstance(key[1], bytes) and len(key[1]) == 1 and b"1" <= key[1] <= b"9":
            index = int(key[1]) - 1
            if index < len(self.tabs):
                return self._run_command("/sessions " + self.tabs[index])
            return None
        if key == ("shift_tab",):
            from ..policy import active_profile
            if active_profile().read_only:
                self._info("[read-only workspace policy]")
                return None
            cur = STATE.PERMISSIONS.get("mode", STATE.MODE)
            if cur == "edit":
                STATE.MODE = "plan"
                STATE.PERMISSIONS["mode"] = "plan"
                self._yolo_armed = False
                self._info("mode → plan (Shift-Tab again to arm yolo)")
            elif cur == "plan":
                if not self._yolo_armed:
                    self._yolo_armed = True
                    self._info("⚠ Shift-Tab again to enter YOLO mode (any other key cancels)")
                else:
                    STATE.MODE = "yolo"
                    STATE.PERMISSIONS["mode"] = "yolo"
                    self._yolo_armed = False
                    self._info("⚠ mode → yolo (all confirmations bypassed; Shift-Tab returns to edit)")
            else:
                STATE.MODE = "edit"
                STATE.PERMISSIONS["mode"] = "edit"
                self._yolo_armed = False
                self._info("mode → edit")
            return None
        if key == ("ctrl", "c"):
            if self.status["working"]:
                self.abort_event.set()
                self._ctrl_c_ts = 0.0
                return None
            now = time.monotonic()
            if self._ctrl_c_ts and (now - self._ctrl_c_ts) <= 1.5:
                self._ctrl_c_ts = 0.0
                return "quit"
            self._ctrl_c_ts = now
            self._info("Press Ctrl-C again to exit")
            return None
        if key == ("ctrl", "p"):
            self.open_picker("models")
            return None
        panels = {("ctrl", "k"): "palette", ("ctrl", "f"): "files",
                  ("ctrl", "r"): "history", ("ctrl", "t"): "status"}
        panels.update(self.shortcuts)
        if key in panels:
            self._open_panel(panels[key])
            return None
        if key == ("ctrl", "v"):
            self._attach_clipboard_image()
            return None
        if key == ("ctrl", "o"):
            self.expand_tools = not self.expand_tools
            self.transcript_version += 1
            self._info(f"[tool outputs: {'expanded' if self.expand_tools else 'compact'}]")
            return None
        if key == ("ctrl", "g"):
            self._open_external_editor()
            return None
        if key in (("alt", b"\r"), ("alt", b"\n")):
            self.input_cursor = min(self.input_cursor, len(self.input_buffer))
            self.input_buffer = (self.input_buffer[:self.input_cursor] + "\n"
                                 + self.input_buffer[self.input_cursor:])
            self.input_cursor += 1
            self.menu_dismissed = True
            return None
        items = self.menu_items()
        if key == ("enter",):
            if items:
                completed = items[min(self.menu_index, len(items) - 1)][0]
                is_slash = completed.startswith("/")
                needs_more = (
                    not is_slash
                    or completed.endswith(" ")
                    or bool(re.fullmatch(r"/(?:model|models) @[^:]+", completed))
                    or completed in ("/providers add", "/providers key",
                                     "/providers default", "/providers remove",
                                     "/sessions search", "/sessions export", "/shell")
                )
                if needs_more:
                    self._accept_menu(items)
                    return None
                # Complete slash command: execute immediately on Enter!
                self.input_buffer = ""
                self.input_cursor = 0
                self.menu_index = 0
                self.menu_dismissed = False
                self._record_history(completed)
                return self._run_command(completed)
            text = self.input_buffer.strip()
            self.input_buffer = ""
            self.input_cursor = 0
            self.menu_index = 0
            self.menu_dismissed = False
            if not text:
                return None
            self._record_history(text)
            if text.startswith("/"):
                return self._run_command(text)
            if self.view != "main":
                # typing a message means talking to the MAIN agent — jump back
                self.switch_view("main")
            if self.status["working"]:
                if self._rewinding or self._running_shell:
                    self.pending_message = text
                else:
                    self.steering_queue.put(text)  # delivered between rounds
                    self._info(f"[steered: {text[:60]}]")
            else:
                self.pending_message = text
            return None
        if key == ("tab",):
            if items:
                self._accept_menu(items)
            return None
        if key == ("escape",) and items:
            self.menu_dismissed = True
            return None
        if key == ("backspace",):
            self.input_cursor = min(self.input_cursor, len(self.input_buffer))
            if self.input_cursor:
                self.input_buffer = (self.input_buffer[:self.input_cursor - 1]
                                     + self.input_buffer[self.input_cursor:])
                self.input_cursor -= 1
            self.menu_index = 0
            self.menu_dismissed = False
        elif key[0] in ("char", "paste"):
            text = key[1]
            if key[0] == "paste":
                img_path = _core._pasted_image_path(strip_ansi(text))
                if img_path is not None:
                    text = f'@"{img_path}" ' if " " in img_path else f"@{img_path} "
                else:
                    text = re.sub(r"[\r\n]+", " ", strip_ansi(text))
                    text = "".join(c for c in text if c >= " " or c == "\t")
            self.input_cursor = min(self.input_cursor, len(self.input_buffer))
            self.input_buffer = (self.input_buffer[:self.input_cursor] + text
                                 + self.input_buffer[self.input_cursor:])
            self.input_cursor += len(text)
            self.menu_index = 0
            self.menu_dismissed = False
        elif key == ("left",):
            self.input_cursor = max(0, min(self.input_cursor, len(self.input_buffer)) - 1)
        elif key == ("right",):
            self.input_cursor = min(len(self.input_buffer), self.input_cursor + 1)
        elif key == ("ctrl", "a"):
            self.input_cursor = 0
        elif key == ("ctrl", "e"):
            self.input_cursor = len(self.input_buffer)
        elif key == ("ctrl", "w"):
            self.input_cursor = min(self.input_cursor, len(self.input_buffer))
            prefix = self.input_buffer[:self.input_cursor]
            word_start = len(prefix.rstrip())
            while word_start > 0 and not prefix[word_start - 1].isspace():
                word_start -= 1
            self.input_buffer = prefix[:word_start] + self.input_buffer[self.input_cursor:]
            self.input_cursor = word_start
        elif key == ("delete",):
            self.input_cursor = min(self.input_cursor, len(self.input_buffer))
            self.input_buffer = (self.input_buffer[:self.input_cursor]
                                 + self.input_buffer[self.input_cursor + 1:])
        elif key == ("ctrl", "u"):
            self.input_cursor = min(self.input_cursor, len(self.input_buffer))
            self.input_buffer = self.input_buffer[self.input_cursor:]
            self.input_cursor = 0
            self.menu_index = 0
            self.menu_dismissed = False
        elif key[0] == "wheel":
            # mouse wheel: 3 lines per notch (menu open -> ignore)
            if not items:
                if key[1] == "up":
                    self.scroll_offset += 3
                else:
                    self.scroll_offset = max(0, self.scroll_offset - 3)
        elif key == ("up",):
            if items:
                self.menu_index = (min(self.menu_index, len(items) - 1) - 1) % len(items)
            elif not self._move_multiline_cursor(-1):
                self.scroll_offset += 1
        elif key == ("pageup",):
            self.scroll_offset += 10
        elif key == ("down",):
            if items:
                self.menu_index = (self.menu_index + 1) % len(items)
            elif not self._move_multiline_cursor(1):
                self.scroll_offset = max(0, self.scroll_offset - 1)
        elif key == ("pagedown",):
            self.scroll_offset = max(0, self.scroll_offset - 10)
        elif key == ("home",):
            self.scroll_offset = 10 ** 9
        elif key == ("end",):
            self.scroll_offset = 0
        elif key in (("alt", b"p"), ("alt", b"P")):
            self._history_step(-1)
        elif key in (("alt", b"n"), ("alt", b"N"), ("ctrl", "n")):
            self._history_step(1)
        elif key == ("ctrl", "d") and not self.input_buffer:
            return self._run_command("/quit")
        return None



__all__ = ["TuiController"]
