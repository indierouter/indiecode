"""Subagent routing, profiles, live progress registry, and the `task` tool."""
import json
import threading
import tempfile
from pathlib import Path
from .execution_context import _tool_context
from .mcp import _sanitize_tool_name
from .tools.common import ensure_private_directory
from .sessions import _session_stem
from .state import MAX_ACTIVE_SUBAGENTS, STATE, _emit, _log

REG_MAX_ENTRIES = 60       # cap completed entries in SUBAGENT_REGISTRY
REG_EVENT_CAP = 400        # per-subagent event log cap
REG_RESULT_VIEW = 400      # chars of a tool result kept for display

REPORT_HEAD = 6000         # subagent final report: keep head ...
REPORT_TAIL = 1500         # ... and tail, trim the middle

SUBAGENT_SYSTEM_PROMPT = """\
You are a subagent spawned by a parent coding agent to complete ONE task.
You have your own fresh context and a subset of tools. Complete the task fully,
verify your work (run tests, re-read files), then report back concisely:
what you did, what you changed (file paths), and the outcome. Do not ask
questions; make reasonable decisions and note assumptions in your report.
"""

SUBAGENT_TOOLS = {"repo", "read", "write", "edit", "bash", "search", "ls", "skill"}
SUBAGENT_SEMAPHORE = threading.Semaphore(MAX_ACTIVE_SUBAGENTS)


def load_model_routes(strict: bool = False):
    f = STATE.HARNESS_HOME / "models.json"
    if f.is_file():
        try:
            data = json.loads(f.read_text())
            if isinstance(data, dict):
                STATE.MODEL_ROUTES.clear()
                STATE.MODEL_ROUTES.update(data)
        except (json.JSONDecodeError, OSError) as e:
            _log(f"[models.json failed: {e}]")
            if strict:
                raise


def resolve_model(route_or_model: str | None) -> str:
    """Resolve a models.json route to a model id or @provider:model ref."""
    current = route_or_model or STATE.MODEL_ROUTES.get("subagent", STATE.MODEL)
    seen = set()
    while isinstance(current, str) and current in STATE.MODEL_ROUTES:
        if current in seen:
            raise ValueError(f"circular model route '{current}'")
        seen.add(current)
        current = STATE.MODEL_ROUTES[current]
    return current


def load_subagent_defs(strict: bool = False):
    f = STATE.HARNESS_HOME / "subagents.json"
    if f.is_file():
        try:
            defs = json.loads(f.read_text())
            if isinstance(defs, dict):
                STATE.SUBAGENT_DEFS.clear()
                STATE.SUBAGENT_DEFS.update({k: v for k, v in defs.items() if isinstance(v, dict)})
        except (json.JSONDecodeError, OSError) as e:
            _log(f"[subagents.json failed: {e}]")
            if strict:
                raise


def _prune_subagent_registry_locked():
    reg = STATE.SUBAGENT_REGISTRY
    if len(reg) <= REG_MAX_ENTRIES:
        return
    finished = [k for k, v in reg.items()
                if v.get("status") not in ("starting", "running")]
    for k in finished[:max(0, len(reg) - REG_MAX_ENTRIES)]:
        reg.pop(k, None)


def _clear_finished_subagents():
    with STATE.SUBAGENT_REGISTRY_LOCK:
        reg = STATE.SUBAGENT_REGISTRY
        for k in [k for k, v in reg.items()
                  if v.get("status") not in ("starting", "running")]:
            reg.pop(k, None)


def _resolve_subagent_config(name=None, model=None, tools=None, max_rounds=None,
                             reserve: bool = False):
    """Merge task-call args over a named profile (if any) over the defaults."""
    profile = STATE.SUBAGENT_DEFS.get(name or "", {})
    resolved_model = model or profile.get("model")
    resolved_tools = tools if tools is not None else profile.get("tools")
    if isinstance(resolved_tools, str):
        try:
            resolved_tools = json.loads(resolved_tools)
        except json.JSONDecodeError:
            resolved_tools = [t.strip() for t in resolved_tools.split(",") if t.strip()]
    if resolved_tools is not None and (not isinstance(resolved_tools, list)
                                       or not all(isinstance(t, str) for t in resolved_tools)):
        raise ValueError("tools must be a list of tool names")
    if "tools" in profile:
        ceiling = profile["tools"]
        if not isinstance(ceiling, list):
            raise ValueError("profile tools must be a list")
        resolved_tools = [tool for tool in (resolved_tools or []) if tool in ceiling]
    for value in (max_rounds, profile.get("max_rounds")):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError("max_rounds must be a non-negative integer")
    resolved_rounds = max_rounds or profile.get("max_rounds")
    if profile.get("max_rounds"):
        resolved_rounds = min(resolved_rounds, profile["max_rounds"])
    with STATE.SUBAGENT_REGISTRY_LOCK:
        reg = STATE.SUBAGENT_REGISTRY
        if name:
            active = {k for k, v in reg.items()
                      if v.get("status") in ("starting", "running")}
            if name not in active:
                display = name
            else:
                idx = 2
                while f"{name}-{idx}" in active:
                    idx += 1
                display = f"{name}-{idx}"
        else:
            idx = len(reg) + 1
            while f"task-{idx}" in reg:
                idx += 1
            display = f"task-{idx}"
        if reserve:
            reg[display] = {
                "name": display, "model": "", "status": "starting",
                "rounds": 0, "last": "starting", "events": [], "result": ""}
            _prune_subagent_registry_locked()
    return display, resolved_model, resolved_tools, resolved_rounds


def _reg_update(name: str, **fields):
    with STATE.SUBAGENT_REGISTRY_LOCK:
        entry = STATE.SUBAGENT_REGISTRY.setdefault(
            name, {"name": name, "model": "", "status": "starting",
                   "rounds": 0, "last": "", "events": [], "result": ""})
        entry.update(fields)
        return entry


def _reg_event(name: str, kind: str, detail: str = ""):
    with STATE.SUBAGENT_REGISTRY_LOCK:
        entry = STATE.SUBAGENT_REGISTRY.setdefault(
            name, {"name": name, "model": "", "status": "running",
                   "rounds": 0, "last": "", "events": [], "result": ""})
        entry["last"] = f"{kind}: {detail[:80]}" if detail else kind
        ev = entry["events"]
        ev.append((kind, detail[:REG_RESULT_VIEW]))
        if len(ev) > REG_EVENT_CAP:
            del ev[:len(ev) - REG_EVENT_CAP]


class _SubagentForwarder:
    """Queue-like adapter passed to agent_loop as event_queue for a subagent."""

    def __init__(self, name: str, model: str):
        self.name, self.model = name, model
        _reg_update(name, model=model, status="running", rounds=0)
        if STATE.TUI is not None:
            STATE.TUI.event_queue.put(("subagent_start", name, model))
        _emit({"type": "subagent_start", "name": name, "model": model})

    def put(self, ev):
        kind = ev[0]
        if kind == "thinking_start":
            with STATE.SUBAGENT_REGISTRY_LOCK:
                e = STATE.SUBAGENT_REGISTRY.get(self.name)
                if e is not None:
                    e["rounds"] += 1
            return
        if kind == "tool_call":
            _reg_event(self.name, "tool", f"{ev[1]} {ev[2]}")
            if STATE.TUI is not None:
                STATE.TUI.event_queue.put(("subagent_tool", self.name, *ev[1:]))
            _emit({"type": "subagent_event", "name": self.name,
                   "kind": "tool_call", "tool": ev[1], "arguments": ev[2]})
        elif kind == "tool_result":
            _reg_event(self.name, "result", f"{ev[1]} {ev[2]}")
            if STATE.TUI is not None:
                STATE.TUI.event_queue.put(("subagent_tool_result", self.name, *ev[1:]))
            _emit({"type": "subagent_event", "name": self.name,
                   "kind": "tool_result", "tool": ev[1], "result": ev[2]})
        elif kind == "tool_output":
            if STATE.TUI is not None:
                STATE.TUI.event_queue.put(("subagent_tool_output", self.name, ev[1], ev[2]))
            _emit({"type": "subagent_event", "name": self.name,
                   "kind": "tool_output", "tool_call_id": ev[1], "chunk": ev[2]})

    def qsize(self):
        return STATE.TUI.event_queue.qsize() if STATE.TUI is not None else 0

    def finish(self, result: str, status: str = "done"):
        fields = {"status": status, "result": result}
        if status != "done":
            fields["last"] = f"{status}: {result[:80]}"
        _reg_update(self.name, **fields)
        if STATE.TUI is not None:
            STATE.TUI.event_queue.put(("subagent_done", self.name, result, status))
        _emit({"type": "subagent_done", "name": self.name,
               "status": status, "result": result})


def build_subagent_prompt(scratch_dir: Path | None = None) -> str:
    """Base subagent prompt + project context: cwd, scratch dir, instructions, skills."""
    from . import core as _core
    parts = [SUBAGENT_SYSTEM_PROMPT, f"Working directory: {STATE.CWD}"]
    if scratch_dir is not None:
        parts.append(f"Scratch directory (isolated temp space for this task): {scratch_dir}")
    ctx = [f"--- {p.name} ({kind}) ---\n{content.strip()}"
           for kind, p, content in _core.load_instruction_files() if content.strip()]
    if ctx:
        parts.append("Project instructions (auto-loaded):\n" + "\n\n".join(ctx))
    try:
        skills = [s["name"] for s in _core.discover_skills()]
    except Exception:
        skills = []
    if skills:
        parts.append(f"Available skills (load via the skill tool): {', '.join(skills)}")
    out = "\n\n".join(parts)
    context_limit = min(STATE.SUBAGENT_CONTEXT_MAX, max(1024, STATE.CONTEXT_TOKENS // 2)) if STATE.CONTEXT_TOKENS else STATE.SUBAGENT_CONTEXT_MAX
    if len(out) > context_limit:
        out = out[:context_limit] + "\n…(project context truncated)"
    return out


def _truncate_report(text: str) -> str:
    if not text or len(text) <= REPORT_HEAD + REPORT_TAIL:
        return text
    trimmed = len(text) - REPORT_HEAD - REPORT_TAIL
    return (text[:REPORT_HEAD]
            + f"\n…[{trimmed} chars trimmed — ask for details if needed]…\n"
            + text[-REPORT_TAIL:])


def tool_task(prompt: str, name: str | None = None, model: str | None = None,
              tools: list | None = None, max_rounds: int | None = None) -> str:
    """Run a named (or anonymous) subagent to completion and return its report."""
    from . import core as _core, permissions as _permissions
    display, prof_model, prof_tools, prof_rounds = _resolve_subagent_config(
        name, model, tools, max_rounds, reserve=True)
    resolved = resolve_model(prof_model)
    capabilities = _tool_context().get("capabilities") or _core.current_capabilities()
    allowed = set(prof_tools) if prof_tools is not None else set(SUBAGENT_TOOLS)
    allowed &= SUBAGENT_TOOLS | set(capabilities.tools)
    allowed.discard("task")  # recursion can deadlock the admission semaphore
    if STATE.PERMISSIONS.get("mode", STATE.MODE) == "plan":
        allowed &= _permissions.READ_ONLY_TOOLS
    schemas = [s for s in capabilities.schemas if s["function"]["name"] in allowed]
    ensure_private_directory(STATE.SPOOL_DIR)
    scratch_dir = Path(tempfile.mkdtemp(dir=STATE.SPOOL_DIR,
                                       prefix=f"task-{_sanitize_tool_name(display)[:48]}-"))
    messages = [{"role": "system", "content": build_subagent_prompt(scratch_dir=scratch_dir)},
                {"role": "user", "content": prompt}]
    _log(f"[subagent started: {display}, model={resolved}, tools={sorted(allowed)}]")
    fwd = _SubagentForwarder(display, resolved)
    abort_evt = _tool_context().get("abort_evt")
    parent_runtime = _tool_context().get("runtime")
    parent_session = parent_runtime.session if parent_runtime is not None else None
    parent_stem = _session_stem(parent_session) if parent_session is not None else ""
    acquired = False
    while not acquired:
        if abort_evt is not None and abort_evt.is_set():
            fwd.finish("[aborted before start]", status="aborted")
            raise KeyboardInterrupt
        acquired = SUBAGENT_SEMAPHORE.acquire(timeout=0.1)
    try:
        result = _core.agent_loop(
            messages, schemas, model=resolved,
            max_rounds=prof_rounds or STATE.SUBAGENT_MAX_TOOL_ROUNDS, session=None,
            compact=True, stream=False, event_queue=fwd,
            abort_evt=abort_evt, capabilities=capabilities,
            allowed_tools=allowed, session_stem=parent_stem)
    except BaseException as e:
        status = "aborted" if isinstance(e, KeyboardInterrupt) else "failed"
        fwd.finish(f"{status}: {type(e).__name__}: {e}", status=status)
        raise
    finally:
        SUBAGENT_SEMAPHORE.release()
    fwd.finish(result or "[subagent returned no output]")
    _log(f"[subagent finished: {display}]")
    return _truncate_report(result) or "[subagent returned no output]"


TASK_SCHEMA = {"type": "function", "function": {
    "name": "task",
    "description": ("Delegate a task to a subagent with its own fresh context. "
                    "Multiple task calls in one message run in parallel. Use for "
                    "independent workstreams; do NOT assign overlapping files to "
                    "parallel subagents. Give every subagent a short snake_case "
                    "name — the user watches progress by name via /agents. If the "
                    "name matches a profile in subagents.json, its model/tools/"
                    "max_rounds apply (explicit tools and rounds may narrow these limits). The subagent "
                    "reports back when done."),
    "parameters": {"type": "object", "properties": {
        "prompt": {"type": "string", "description": "the complete task for the subagent"},
        "name": {"type": "string", "description": "short label / profile name, e.g. auth-fixer or researcher"},
        "model": {"type": "string", "description": "model route (default/subagent/cheap) or explicit model id"},
        "tools": {"type": "array", "items": {"type": "string"}, "description": "restrict subagent tools"},
        "max_rounds": {"type": "integer", "description": "max tool rounds (default 200; 0 uses the configured default)"},
    }, "required": ["prompt"]}}}
