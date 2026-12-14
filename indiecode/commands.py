"""Shared slash commands, dynamic completion, and the readline REPL."""
import base64
import json
import os
import queue
import re
import sqlite3
import stat
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from . import core as _core
from . import mcp as _mcp
from . import permissions as _permissions
from . import providers as _providers
from . import sessions as _sessions
from . import subagents as _subagents
from .state import (
    BUILTIN_PROVIDERS,
    MODE_COLOR,
    REASONING_EFFORT_LEVELS,
    STATE,
    __version__,
    _redact,
    dim,
    green,
)
from .tui import rendering as _rendering
from .tools.common import write_private_text

# ---------------------------------------------------------------- REPL

# slash commands: description + optional argument values (with descriptions).
# Single source of truth for the REPL completer and the TUI dropdown menu.
COMMAND_SPECS = {
    "/new":     ("start a fresh session", {}),
    "/branch":  ("fork the current conversation into a new session", {}),
    "/compact": ("summarize old context to free tokens", {}),
    "/about":   ("show model, session and tool info", {}),
    "/status":  ("show workspace, usage and durable jobs", {}),
    "/context": ("inspect the context estimate and provider usage", {}),
    "/palette": ("find a slash command (TUI: Ctrl-K)", {}),
    "/files":   ("find workspace files to attach (TUI: Ctrl-F)", {}),
    "/history": ("search prompt history (TUI: Ctrl-R)", {}),
    "/bandwidth": ("set TUI refresh rate for slow terminals", {"low": "reduce live redraws", "normal": "restore live redraws"}),
    "/shell":   ("run a command with the normal shell permissions", {}),
    "/models":  ("list/pick models across providers / switch model", {
        "pick": "open interactive searchable model picker (or Ctrl-P)",
        "refresh": "refetch every configured provider's model list"}),
    "/model":   ("switch the active model / provider (auto-fetches model lists)", {
        "pick": "open interactive searchable model picker (or Ctrl-P)"}),
    "/providers": ("list/pick/select/add/key/default/remove API providers", {
        "pick": "open interactive searchable provider picker (or Ctrl-P)",
        "key": "set an API key: key <name> <api_key>",
        "add": "add <name> <base_url> [api_key]",
        "default": "set the startup default provider",
        "remove": "remove a provider by name"}),
    "/init":    ("generate a starter AGENTS.md for this repo", {}),
    "/mode":    ("set the permission mode", {
        "plan": "read-only tools only",
        "edit": "auto-approve edits, confirm dangerous actions (default)",
        "yolo": "approve everything — no confirmations"}),
    "/think":   ("show or hide the model's reasoning output", {
        "on": "display reasoning (dimmed)",
        "off": "hide reasoning (default)"}),
    "/effort":  ("set model thinking effort level (reasoning_effort)", {
        "low": "low thinking effort",
        "medium": "medium thinking effort",
        "high": "high thinking effort",
        "xhigh": "extra-high thinking effort",
        "none": "disable model thinking",
        "default": "use model default effort"}),
    "/codemode": ("configure programmatic Python tool orchestration", {
        "on": "enable codemode alongside regular tools (default)",
        "only": "expose ONLY codemode (saves schema tokens with large MCPs)",
        "off": "disable codemode"}),
    "/perms":   ("show permission mode and allow/deny rules", {}),
    "/trust":   ("trust this project's mcp.json/plugins (hash-pinned; subcommands: ttl <days>, prune, revoke)", {
        "ttl": "trust with expiry: /trust ttl <days>",
        "prune": "remove expired or nonexistent directories from trust.json",
        "revoke": "remove trust for the current project directory"}),
    "/agents":  ("list subagents / view one by name (TUI: switches its view)", {}),
    "/mcps":    ("list connected/configured MCP servers, inspect tools, or reconnect", {
        "list": "list all connected and configured MCP servers",
        "reconnect": "transactionally reconnect configured MCP servers"}),
    "/skills":  ("list, filter, inspect, or reload discovered SKILL.md skills", {
        "list": "list all discovered skills",
        "reload": "refresh skills and the system prompt"}),
    "/hooks":   ("list active lifecycle hooks (plugins & hooks.json) or reload", {
        "list": "list all active lifecycle hooks",
        "reload": "reload plugins and hooks.json"}),
    "/reload":  ("hot reload capabilities without restarting", {
        "all": "providers, agents, plugins, hooks, instructions, skills and MCP",
        "mcp": "reconnect MCP servers",
        "plugins": "reload plugin tools and hooks",
        "hooks": "reload hooks.json and plugin hooks",
        "skills": "refresh skill advertisements",
        "instructions": "reload AGENTS.md and memory context",
        "agents": "reload model routes and subagent profiles",
        "providers": "reload providers and pricing",
        "theme": "reload theme.json colors"}),
    "/sessions": ("list/search/export/switch sessions; gc removes old state", {
        "pick": "open the searchable session picker",
        "gc": "remove sessions and spool files older than 30 days",
        "search": "search session contents: search TEXT",
        "export": "export current session: export PATH"}),
    "/rewind":  ("restore working-tree files from a turn checkpoint (git)", {
        "list": "list this session's checkpoints",
        "--full": "restore files and conversation before a turn: --full [N]",
        "hard": "also delete post-checkpoint files (confirmed; safety snapshot required)"}),
    "/changes": ("show what the session changed so far (git diff/status)", {}),
    "/copy":    ("copy last reply or fenced code block via OSC 52 clipboard", {
        "last": "copy last assistant reply (default)",
        "code": "copy last fenced code block"}),
    "/paste":   ("attach an image from the system clipboard (or Ctrl-V)", {}),
    "/quit":    ("exit the harness", {}),
}
REPL_COMMANDS = list(COMMAND_SPECS)

_CUSTOM_CMD_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def discover_custom_commands() -> dict[str, dict]:
    """Discover reusable Markdown slash commands from ~/.indiecode/commands/*.md
    and (when trusted) .indiecode/commands/*.md. Built-in commands always win."""
    found: dict[str, dict] = {}
    dirs = [(STATE.HARNESS_HOME / "commands", "user")]
    if _permissions.is_trusted(STATE.CWD):
        dirs.append((STATE.CWD / ".indiecode" / "commands", "project"))
    for d, scope in dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.md")):
            if not p.is_file() or p.is_symlink():
                continue
            slug = p.stem.lower()
            cmd_name = f"/{slug}"
            if cmd_name in COMMAND_SPECS or not _CUSTOM_CMD_SLUG_RE.match(slug):
                continue
            try:
                raw = p.read_text(errors="replace")[:32768]
            except OSError:
                continue
            meta, body = _core._parse_frontmatter(raw)
            body = body.strip()
            if not body:
                continue
            first_line = next((ln.strip().lstrip("#").strip() for ln in body.splitlines() if ln.strip()), "")
            desc = (meta.get("description") or first_line or f"custom {scope} command")[:80]
            found[cmd_name] = {"name": cmd_name, "description": desc, "body": body,
                               "scope": scope, "path": p}
    return found


def _expand_custom_command(entry: dict, arg: str) -> str:
    body = entry["body"]
    if "$ARGUMENTS" in body:
        return body.replace("$ARGUMENTS", arg)
    return f"{body}\n\n{arg}" if arg else body

def _fmt_ctx(n) -> str:
    """Format token counts cleanly: 1048570 -> '1M', 262144 -> '262k', 999 -> '999'."""
    if not isinstance(n, (int, float)) or n <= 0:
        return "?"
    n = int(n)
    if n >= 1_000_000:
        m = n / 1_048_576 if abs(n - round(n / 1_048_576) * 1_048_576) <= 65536 else n / 1_000_000
        return f"{int(round(m))}M" if abs(m - round(m)) < 0.05 else f"{m:.1f}M"
    if n >= 1_000:
        return f"{n // 1000}k"
    return str(n)

def _provider_short_host(cfg: dict) -> str:
    url = str(cfg.get("base_url") or "")
    host = url.split("//", 1)[-1].split("/", 1)[0]
    return host or url

def _provider_has_key(cfg: dict) -> bool:
    if cfg.get("api_key") or cfg.get("api_key_command"):
        return True
    envvar = cfg.get("api_key_env")
    return bool(envvar and os.environ.get(envvar))

def _provider_badge(name: str, cfg: dict) -> str:
    parts = []
    if name == STATE.ACTIVE_PROVIDER:
        parts.append("● active")
    elif cfg.get("default"):
        parts.append("★ default")
    if _provider_has_key(cfg):
        parts.append("✓ ready")
    elif cfg.get("api_key_env"):
        parts.append(f"✗ {cfg['api_key_env']}")
    cached = STATE._MODELS_CACHE.get(name, (0, []))[1]
    if cached:
        parts.append(f"{len(cached)} models")
    elif cfg.get("model"):
        parts.append(f"default: {cfg['model']}")
    parts.append(_provider_short_host(cfg))
    return " · ".join(parts)

def _filter_menu_items(vals: list, arg: str, buffer: str, substring: bool = True) -> list:
    """Shared dropdown filter: prefix match first, then substring match on label/description."""
    arg = arg.lstrip()
    if not arg:
        return vals
    low = arg.lower()
    pref = [v for v in vals if v[1].lower().startswith(low) and v[0] != buffer]
    if pref or not substring:
        return pref
    return [v for v in vals
            if (low in v[1].lower() or low in v[2].lower()) and v[0] != buffer]

def _menu_models(cmd: str) -> list:
    vals = []
    active_bare = STATE.MODEL.partition(":")[2] if STATE.MODEL.startswith("@") else STATE.MODEL
    for name, cfg in STATE.PROVIDERS.items():
        vals.append((f"{cmd} @{name}", f"@{name}", _provider_badge(name, cfg)))
        for mid, ctx in STATE._MODELS_CACHE.get(name, (0, []))[1]:
            is_cur = (name == STATE.ACTIVE_PROVIDER and mid == active_bare) or STATE.MODEL == f"@{name}:{mid}"
            desc = (f"● active · ctx {_fmt_ctx(ctx)}" if is_cur else f"ctx {_fmt_ctx(ctx)}")
            vals.append((f"{cmd} @{name}:{mid}", f"@{name}:{mid}", desc))
    seen, out = set(), []
    for c, l, d in vals:
        if c not in seen:
            seen.add(c)
            out.append((c, l, d))
    out.sort(key=lambda v: v[1])
    return out

def _menu_providers(cmd: str) -> list:
    actions = [(f"{cmd} {v}", v, d) for v, d in COMMAND_SPECS[cmd][1].items()]
    prov_rows = []
    for name, cfg in STATE.PROVIDERS.items():
        rank = (0 if name == STATE.ACTIVE_PROVIDER else
                1 if cfg.get("default") else
                2 if _provider_has_key(cfg) else 3, name)
        prov_rows.append((rank, (f"{cmd} {name}", name, _provider_badge(name, cfg))))
    prov_rows.sort(key=lambda r: r[0])
    return actions + [row for _, row in prov_rows]

def _menu_mcps(cmd: str) -> list:
    caps = _core.current_capabilities()
    live_by_name = {srv.name: (srv, sch, disp) for srv, sch, disp in caps.mcp}
    cfg_all = _mcp.load_mcp_config()
    vals = [(f"{cmd} list", "list", f"show all MCP servers ({len(live_by_name)} connected)")]
    for n in sorted(live_by_name):
        srv, sch, disp = live_by_name[n]
        alive = isinstance(srv, _mcp.HttpMcpServer) or (srv.proc is not None and srv.proc.poll() is None)
        tr = "http" if isinstance(srv, _mcp.HttpMcpServer) else ("running" if alive else "stopped")
        sample = ", ".join(sorted(disp.values())[:4])
        desc = f"● {tr} · {len(sch)} tool(s)" + (f": {sample}" if sample else "")
        vals.append((f"{cmd} {n}", n, desc))
    for n, scfg in sorted(cfg_all.items()):
        if n in live_by_name:
            continue
        st = "disabled" if scfg.get("enabled") is False else "disconnected"
        vals.append((f"{cmd} {n}", n, f"○ {st} (configured in mcp.json)"))
    vals.append((f"{cmd} reconnect", "reconnect", "reconnect all configured MCP servers"))
    return vals

def _menu_skills(cmd: str) -> list:
    skills = _core.discover_skills()
    vals = [
        (f"{cmd} list", "list", f"show all discovered skills ({len(skills)} found)"),
        (f"{cmd} reload", "reload", "refresh skills and system prompt"),
    ]
    for s in skills:
        scope = s.get("scope", "user")
        trust_tag = "" if s.get("trusted", True) else " · UNTRUSTED"
        desc = f"[{scope}{trust_tag}] {s.get('description') or '(no description)'}"
        vals.append((f"{cmd} {s['name']}", s["name"], desc))
    return vals

def _menu_agents(cmd: str) -> list:
    with STATE.SUBAGENT_REGISTRY_LOCK:
        agents = [(f"{cmd} main", "main", "back to the main conversation")]
        agents += [(f"{cmd} {v['name']}", v["name"],
                    f"{v.get('status', '?')} · {v.get('model', '?')} · "
                    f"r{v.get('rounds', 0)} · {v.get('last', '')[:40]}")
                   for v in STATE.SUBAGENT_REGISTRY.values()]
    return agents

def _menu_sessions(cmd: str) -> list:
    vals = [(f"{cmd} {v}", v, d) for v, d in COMMAND_SPECS[cmd][1].items()]
    vals += [(f"{cmd} {p.stem}", p.stem, "resume this session")
             for p in reversed(_sessions.list_sessions()[-20:])]
    return vals

def command_menu_items(buffer: str) -> list:
    """Dropdown candidates for the current input line. Returns a list of
    (completion, label, description) tuples. Empty when nothing to suggest
    (no leading slash, unknown command, or the line is already complete)."""
    if not buffer.startswith("/"):
        return []
    cmd, sep, arg = buffer.partition(" ")
    arg_s = arg.lstrip()
    if cmd in ("/model", "/models"):
        vals = _menu_models(cmd)
        if not sep or not arg_s:
            return vals
        if arg_s.startswith("@"):
            return _filter_menu_items(vals, arg_s, buffer, substring=False)
        extra = [(f"{cmd} {k}", k, f"route → {v}") for k, v in sorted(STATE.MODEL_ROUTES.items())]
        extra += [(f"{cmd} {v}", v, d) for v, d in COMMAND_SPECS[cmd][1].items()]
        return _filter_menu_items(extra + vals, arg_s, buffer)
    if cmd == "/providers":
        if sep and any(arg_s.startswith(act + " ") for act in ("default", "remove", "key")):
            act, _, rest = arg_s.partition(" ")
            rest = rest.lstrip()
            sub_vals = [(f"{cmd} {act} {name}" + (" " if act == "key" else ""),
                         f"{act} {name}", _provider_badge(name, cfg))
                        for name, cfg in sorted(STATE.PROVIDERS.items())
                        if name.startswith(rest) and f"{cmd} {act} {name}" != buffer]
            return sub_vals
        return _filter_menu_items(_menu_providers(cmd), arg_s if sep else "", buffer)
    if cmd == "/mcps":
        if sep and arg_s.startswith("reconnect "):
            rest = arg_s[len("reconnect "):].lstrip()
            live = {srv.name for srv, _, _ in _core.current_capabilities().mcp}
            all_names = sorted(live | set(_mcp.load_mcp_config()))
            return _filter_menu_items(
                [(f"{cmd} reconnect {n}", f"reconnect {n}", "reconnect this MCP server")
                 for n in all_names], rest, buffer)
        return _filter_menu_items(_menu_mcps(cmd), arg_s if sep else "", buffer)
    if cmd == "/skills":
        return _filter_menu_items(_menu_skills(cmd), arg_s if sep else "", buffer)
    if cmd == "/agents":
        return _filter_menu_items(_menu_agents(cmd), arg_s if sep else "", buffer, substring=False)
    if cmd == "/sessions":
        return _filter_menu_items(_menu_sessions(cmd), arg_s if sep else "", buffer, substring=False)
    spec = COMMAND_SPECS.get(cmd)
    if not sep:
        if spec is not None:
            if spec[1]:
                return [(f"{cmd} {v}", v, d) for v, d in spec[1].items()]
            return []
        items = [(c + (" " if COMMAND_SPECS[c][1] else ""), c, COMMAND_SPECS[c][0])
                 for c in sorted(COMMAND_SPECS) if c.startswith(cmd)]
        for cname, info in sorted(discover_custom_commands().items()):
            if cname.startswith(cmd):
                items.append((cname + " ", cname, f"[{info['scope']}] {info['description']}"))
        return items
    if spec is None or not spec[1]:
        return []
    return _filter_menu_items([(f"{cmd} {v}", v, d) for v, d in spec[1].items()],
                              arg_s, buffer, substring=False)

def _complete_path(text: str) -> list:
    """Tab-completion for file/directory paths."""
    if text.endswith("/") or os.path.isdir(text):
        search, base = (text.rstrip("/") or "/"), ""
    elif not text:
        search, base = ".", ""
    else:
        search = os.path.dirname(text) or "."
        base = os.path.basename(text)
    try:
        entries = os.listdir(search)
    except OSError:
        return []
    out = []
    for e in sorted(entries):
        if e in (".", ".."):
            continue
        if not base and not e.startswith("."):
            continue  # hide dotfiles unless the user typed a dot
        if e.startswith(base):
            full = os.path.normpath(os.path.join(search, e))
            if os.path.isdir(os.path.join(search, e)):
                full += "/"
            out.append(full)
    return out

def _make_completer():
    def completer(text, state):
        if text.startswith("/"):
            options = [c for c in REPL_COMMANDS if c.startswith(text)]
        else:
            # argument values for slash commands (e.g. /mode <Tab>)
            try:
                import readline
                line = readline.get_line_buffer().lstrip()
            except Exception:
                line = ""
            cmd, sep, _ = line.partition(" ")
            if sep:
                options = [v[1] for v in command_menu_items(line)
                           if v[1].startswith(text)]
            else:
                options = _complete_path(text)
        return options[state] if state < len(options) else None
    return completer

_PROVIDER_KEY_ARG = re.compile(r"^\s*/providers\s+(?:key\s+\S+|add\s+\S+\s+\S+)\s+(\S)")


def _provider_key_start(line: str) -> int | None:
    match = _PROVIDER_KEY_ARG.match(line)
    return match.start(1) if match else None


def _replace_history(path: Path, write):
    fd, tmp = tempfile.mkstemp(prefix=".history-", dir=path.parent)
    os.close(fd)
    target = Path(tmp)
    try:
        write(target)
        target.replace(path)
    finally:
        target.unlink(missing_ok=True)


def _read_history_lines(path: Path) -> list[str]:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "r", errors="replace") as history:
        os.fchmod(history.fileno(), 0o600)
        lines = history.readlines()
    # Older libedit writes an escaped format. Convert it before checking for
    # credentials so both the TUI and GNU readline see the same plain text.
    legacy = bool(lines and lines[0].rstrip() == "_HiStOrY_V2_")
    if legacy:
        def unescape(line):
            raw = re.sub(rb"\\([0-3][0-7]{2})", lambda m: bytes([int(m[1], 8)]), line.encode())
            return raw.decode("utf-8", errors="replace")
        lines = [unescape(line) for line in lines[1:]]
    retained = [line for line in lines if not _skip_history(line)]
    if legacy or len(retained) != len(lines):
        _replace_history(path, lambda tmp: tmp.write_text("".join(retained)))
    return retained


def setup_readline():
    """Enable line editing (fixes backspace/^H), arrow-key history, and tab
    completion. Stdlib only; degrades gracefully if readline is unavailable."""
    try:
        import readline
        import atexit
    except ImportError:
        return
    hist = STATE.HARNESS_HOME / "history"
    try:
        for line in _read_history_lines(hist)[-1000:]:
            if line.strip():
                readline.add_history(line.rstrip("\n"))
    except OSError:
        pass
    readline.set_auto_history(False)
    readline.set_history_length(1000)
    def _save():
        try:
            count = readline.get_current_history_length()
            items = (readline.get_history_item(i) for i in range(max(1, count - 999), count + 1))
            write_private_text(hist, "".join(item + "\n" for item in items
                                             if item and not _skip_history(item)))
        except OSError:
            pass
    atexit.register(_save)
    readline.set_completer(_make_completer())
    libedit = "libedit" in (readline.__doc__ or "") or getattr(readline, "backend", "") == "editline"
    readline.parse_and_bind("bind ^I rl_complete" if libedit else "tab: complete")
    return readline

def _status_prompt(session) -> str:
    """Dynamic REPL prompt: permission mode + context usage at a glance."""
    mode = STATE.PERMISSIONS.get("mode", STATE.MODE)
    tokens = _core.estimate_tokens(session.messages)
    color = MODE_COLOR.get(mode, green)
    pct = round(100 * tokens / STATE.CONTEXT_TOKENS) if STATE.CONTEXT_TOKENS else 0
    status = color(f"[{mode} {tokens}/{STATE.CONTEXT_TOKENS} ({pct}%)]")
    think = dim(" think") if STATE.SHOW_REASONING else ""
    prompt = f"\n{status}{think} you> "
    try:
        import readline  # noqa: F401
    except ImportError:
        return prompt
    # readline must know which prompt chars are non-printing, or line
    # editing / history navigation wraps at the wrong column
    return re.sub(r"(\x1b\[[0-9;]*m)", "\x01\\1\x02", prompt)

def banner() -> str:
    return (f"indiecode v{__version__} (indiecode.ai) — model={STATE.MODEL}  mode={STATE.PERMISSIONS.get('mode', STATE.MODE)}\n"
            f"base_url={STATE.BASE_URL}  cwd={STATE.CWD}\n"
            f"context budget: ~{_fmt_ctx(STATE.CONTEXT_TOKENS)} tokens (auto-compaction on)\n"
            f"tools: {', '.join(sorted(STATE.TOOLS))}\n"
            f"commands: {'  '.join(REPL_COMMANDS)}  (or Ctrl-D; Ctrl-C aborts current turn)\n")

def cmd_init() -> str:
    """qwen-code-style /init: analyze the repo and generate AGENTS.md."""
    target = STATE.CWD / "AGENTS.md"
    decision, reason = _permissions.check_permission("write", {"path": str(target)})
    if decision != "allow":
        return "ERROR: " + reason
    if target.exists() or target.is_symlink():
        return f"AGENTS.md already exists at {target}, skipping"
    listing = []
    for p in sorted(STATE.CWD.rglob("*")):
        if any(part in {".git", "node_modules", "__pycache__", ".venv"} for part in p.parts):
            continue
        if p.is_file():
            try:
                rel = p.relative_to(STATE.CWD)
            except ValueError:
                continue
            if len(str(rel)) < 200:
                listing.append(str(rel))
        if len(listing) > 400:
            listing.append("...")
            break
    prompt = ("Analyze this repository and write a concise AGENTS.md for coding "
              "agents: build/test commands, project layout, conventions. Output "
              "ONLY the markdown file content, no preamble.\n\n"
              "Files:\n" + "\n".join(listing[:400]))
    content, _, _ = _providers.chat([{"role": "user", "content": prompt}], tools=None, stream=False)
    decision, reason = _permissions.check_permission("write", {"path": str(target)})
    if decision != "allow":
        return "ERROR: " + reason
    with target.open("x", encoding="utf-8") as output:
        output.write((content or "").strip() + "\n")
    return f"wrote {target}"


def _about_info(session) -> str:
    """Shared /about payload for the REPL and the TUI."""
    try:
        active_url = _providers.provider_endpoint(STATE.ACTIVE_PROVIDER)[0]
    except ValueError:
        active_url = STATE.BASE_URL
    return json.dumps({"harness": "indiecode", "version": __version__, "model": STATE.MODEL,
                       "reasoning_effort": STATE.REASONING_EFFORT or "default",
                       "mode": STATE.PERMISSIONS.get("mode", STATE.MODE),
                       "base_url": active_url, "cwd": str(STATE.CWD),
                       "tools": sorted(STATE.TOOLS), "session": str(session.path),
                       "context_tokens": _core.estimate_tokens(session.messages),
                       "context_budget": STATE.CONTEXT_TOKENS,
                       "usage": STATE.GLOBAL_USAGE.snapshot(),
                       "session_usage": session.usage.snapshot() if hasattr(session, "usage") else None,
                       "model_routes": STATE.MODEL_ROUTES,
                       "mcp_servers": [s.name for s, _, _ in STATE.MCP_CONNECTIONS],
                       "skills": [s["name"] for s in _core.discover_skills()],
                       "memory": str(STATE.MEMORY_FILE),
                       "instructions": [str(p) for _, p, _ in _core.load_instruction_files()]}, indent=1)


def context_report(session):
    totals = {}
    for message in tuple(session.messages):
        role = str(message.get("role", "unknown"))
        count, tokens = totals.get(role, (0, 0))
        totals[role] = (count + 1, tokens + _core._estimate_message_tokens(message))
    estimate = sum(tokens for _, tokens in totals.values())
    budget = f"{STATE.CONTEXT_TOKENS:,}" if STATE.CONTEXT_TOKENS else "provider default"
    usage = session.usage.snapshot()
    cost = usage.get("cost_usd")
    rows = [f"Context ~{estimate:,} tokens / {budget}"]
    for role, (count, tokens) in sorted(totals.items()):
        share = round(16 * tokens / max(1, estimate))
        bar = "█" * share + "░" * (16 - share)
        rows.append(f"  {role:<10} {bar} {count:>3} messages    ~{tokens:,} tokens")
    rows += [f"Session provider usage · {usage['requests']:,} requests",
             f"  {usage['prompt_tokens']:,} input · {usage['completion_tokens']:,} output tokens",
             f"  {usage['cache_read_input_tokens']:,} cache read · {usage['cache_creation_input_tokens']:,} cache write tokens",
             f"  Estimated cost ${cost:.6f}" if cost is not None else "  Estimated cost unavailable"]
    return rows


def status_report(session):
    rows = [str(STATE.CWD), f"Session {session.path.stem}",
            f"Model {STATE.MODEL} · {STATE.PERMISSIONS.get('mode', STATE.MODE)} mode"]
    rows += context_report(session)
    rows.append("Durable jobs in this workspace")
    path = STATE.HARNESS_HOME.resolve() / "jobs" / "queue.sqlite"
    if not path.is_file() or path.is_symlink():
        return rows + ["  No jobs"]
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.15)) as db:
            jobs = db.execute("SELECT id,status,attempt FROM jobs WHERE cwd=? ORDER BY id DESC LIMIT 20",
                              (str(STATE.CWD.resolve()),)).fetchall()
    except (OSError, sqlite3.Error):
        return rows + ["  Job queue unavailable"]
    return rows + ([f"  #{job}  {status}  ·  attempt {attempt}" for job, status, attempt in jobs]
                   or ["  No jobs"])


def _branch_session(session):
    session.sync()
    branch = _sessions.Session()
    try:
        branch.append({"type": "branch", "parent_session": session.path.stem})
        for message in tuple(session.messages)[1:]:
            branch.append({"type": "message", "message": message})
        branch.sync()
        branch.messages[:] = _sessions.load_session(branch.path)
    except BaseException:
        branch.close()
        branch.path.unlink(missing_ok=True)
        raise
    return branch


def _switch_session(ref, current):
    path = _sessions.find_session(ref)
    if path is None:
        raise ValueError("no saved sessions")
    if path == current.path:
        return current
    resumed = _sessions.Session(path=path, messages=[])
    try:
        resumed.messages[:] = _sessions.load_session(path)
    except BaseException:
        resumed.close()
        raise
    return resumed


def run_shell(command, *, abort_event=None, event_queue=None, call_id=None):
    output = event_queue if event_queue is not None else queue.Queue()
    result = _core._execute_one_tool_result("bash", json.dumps({"command": command}), abort_evt=abort_event,
                                            event_queue=output, tool_call_id=call_id)
    result.text = _core.workflows.filter_output(result.text)
    return result


def _skip_history(text):
    return _provider_key_start(text) is not None or bool(re.match(r"^\s*/shell(?:\s|$)", text))


def cmd_rewind(arg: str, session, *, on_rewound=None) -> str:
    """Restore working-tree files and, with --full, the prior conversation."""
    stem = _sessions._session_stem(session)
    parts = arg.split()
    if parts != ["list"]:
        decision, reason = _permissions.check_permission("revert", {"checkpoint": arg})
        if decision != "allow":
            return "ERROR: " + reason
    if "--full" in parts:
        usage = "usage: /rewind --full [N] (N = checkpoint number from /rewind list)"
        if parts[0] != "--full" or len(parts) > 2 or (len(parts) == 2 and not re.fullmatch(r"[0-9]+", parts[1])):
            return usage
        root = _sessions.git_repo_root()
        if root is None:
            return "ERROR: full rewind requires a Git working tree"
        if not STATE.CHECKPOINTS_ENABLED:
            return "ERROR: full rewind requires checkpoints to be enabled"
        refs = _sessions.ckpt_refs(stem, cwd=root)
        try:
            points = session.rewind_points(root, refs)
            n = (int(parts[1]) if len(parts) == 2 else
                 next((i for i in range(len(refs), 0, -1) if refs[i - 1] in points), None))
        except ValueError:
            return usage
        except OSError as e:
            return f"ERROR: cannot read session checkpoints ({e})"
        if n is None:
            return "ERROR: no checkpoint with conversation history for this session and working tree"
        if not 1 <= n <= len(refs):
            return f"ERROR: no checkpoint #{n} (have {len(refs)}. See /rewind list.)"
        ref = refs[n - 1]
        if ref not in points:
            return f"ERROR: checkpoint #{n} has no rewindable conversation history. See /rewind list."
        if _permissions.confirm(f"Rewind files and conversation to before turn checkpoint #{n}? "
                                "The current state will be backed up.") != "yes":
            return "full rewind cancelled"
        result, rewound = session.full_rewind(ref, root, points[ref])
        if rewound and on_rewound is not None:
            on_rewound()
        return result

    refs = _sessions.ckpt_refs(stem)
    hard = "hard" in parts
    parts = [p for p in parts if p != "hard"]
    arg = parts[0] if parts else ""
    if arg == "list" or (not arg and not refs):
        if not refs:
            return ("no checkpoints for this session yet (they are created at the "
                    "start of each turn in a git repository)")
        lines = ["checkpoints (oldest first; /rewind N restores, /rewind = latest):"]
        root = _sessions.git_repo_root()
        try:
            points = session.rewind_points(root, refs) if root is not None and hasattr(session, "rewind_points") else {}
        except OSError:
            points = {}
        start = max(0, len(refs) - 20)
        lines += [f"  {i}. {r.rsplit('/', 1)[1]}  {r}" + ("  [--full]" if r in points else "")
                  for i, r in enumerate(refs[start:], start + 1)]
        return "\n".join(lines)
    if len(parts) > 1 or (arg and not arg.isdigit()):
        return "usage: /rewind [list|N] [hard]  (N = checkpoint number from /rewind list)"
    n = int(arg) if arg else len(refs)
    if not (1 <= n <= len(refs)):
        return f"ERROR: no checkpoint #{n} (have {len(refs)}; see /rewind list)"
    if hard and _permissions.confirm("hard rewind deletes files created after the checkpoint. Continue?") != "yes":
        return "hard rewind cancelled"
    return _sessions.git_rewind(refs[n - 1], hard=hard)

def cmd_changes(session) -> str:
    """/changes — cumulative diff of the session so far (git's bookkeeping)."""
    root = _sessions.git_repo_root()
    if root is None:
        return "not a git repository — no change tracking"
    refs = _sessions.ckpt_refs(_sessions._session_stem(session))
    parts = []
    if refs:
        d = _sessions._git(["diff", "--stat", refs[0], "--", ":/"], root)
        stat = [l for l in d.stdout.splitlines() if l.strip()]
        parts.append(f"since session start ({refs[0]}):")
        parts.extend(stat[-15:] if stat else ["  (no tracked changes)"])
    else:
        parts.append("no checkpoints yet — showing current status only:")
    s = _sessions._git(["status", "--short"], root)
    parts.append("current status:")
    parts.extend(l for l in s.stdout.splitlines() if l.strip())
    return "\n".join(parts)

def cmd_model(arg: str, session) -> str:
    """/model [@prov:]<id> — provider-only refs open its model listing."""
    if arg.startswith("@") and ":" not in arg:
        name = arg[1:]
        if name not in STATE.PROVIDERS:
            return f"ERROR: unknown provider '@{name}'"
        # Browsing a provider does not switch the active model by itself.
        models, error = _providers.fetch_models_detail(name, force=True)
        lines = [f"provider '@{name}' — choose /model @{name}:MODEL"]
        if error:
            lines.append(f"ERROR: {error}; manual model IDs are accepted")
        lines.extend(f"  @{name}:{mid}  (ctx {_fmt_ctx(ctx)})" for mid, ctx in models[:50])
        if not models and not error:
            lines.append("(no models reported; manual model IDs are accepted)")
        return "\n".join(lines)
    if not arg:
        models = _providers.fetch_models(STATE.ACTIVE_PROVIDER)
        lines = [f"active model: {STATE.MODEL}  (provider '@{STATE.ACTIVE_PROVIDER}', "
                 f"context ~{STATE.CONTEXT_TOKENS})", "providers:"]
        for name, cfg in STATE.PROVIDERS.items():
            cur = cfg.get("model") or "(no default model set)"
            cached = STATE._MODELS_CACHE.get(name, (0, []))[1]
            extra = f"  [{len(cached)} models fetched]" if cached else ""
            lines.append(f"  @{name:<16} {cur}{extra}")
        if models:
            lines.append(f"models on '@{STATE.ACTIVE_PROVIDER}' (switch: /model @...:<id>):")
            lines.extend(f"  @{STATE.ACTIVE_PROVIDER}:{mid}  (ctx {_fmt_ctx(ctx)})"
                         for mid, ctx in models[:20])
            if len(models) > 20:
                lines.append(f"  … and {len(models) - 20} more (see /model @... tab-completion)")
        else:
            lines.append("(model list unavailable — provider unreachable or no models)")
        return "\n".join(lines)
    try:
        prov, model_id = _providers._resolve_model_target(arg)
    except ValueError as e:
        return f"ERROR: {e}"
    _providers.select_model(arg, resolved_model_id=model_id)
    ctx = _providers.detect_context_tokens(STATE.MODEL)
    if ctx:
        STATE.CONTEXT_TOKENS = ctx
    return (f"model → {arg}  (provider '@{prov}', id '{model_id}', "
            f"context ~{STATE.CONTEXT_TOKENS})")

def cmd_models(arg: str, session) -> str:
    """/models [refresh|route|@provider:model] — aggregate and switch models."""
    if arg and arg != "refresh":
        if arg.startswith("@") and ":" not in arg:
            return cmd_model(arg, session)  # provider -> model submenu/listing
        try:
            resolved = _subagents.resolve_model(arg) if arg in STATE.MODEL_ROUTES else arg
            return cmd_model(resolved, session)
        except ValueError as e:
            return f"ERROR: {e}"
    results = _providers.fetch_all_models(force=(arg == "refresh"))
    lines = [f"active: {STATE.MODEL}  (provider '@{STATE.ACTIVE_PROVIDER}')",
             "switch: /models @provider:model · refresh: /models refresh"]
    if STATE.MODEL_ROUTES:
        lines.append("routes: " + ", ".join(f"{k}={v}" for k, v in STATE.MODEL_ROUTES.items()))
    for name in sorted(results):
        entry = results[name]
        mark = " ← active" if name == STATE.ACTIVE_PROVIDER else ""
        lines.append(f"@{name}{mark}:")
        if entry["error"]:
            lines.append(f"  ERROR: {entry['error']}")
        for mid, ctx in entry["models"][:50]:
            lines.append(f"  @{name}:{mid}  (ctx {_fmt_ctx(ctx)})")
        if not entry["models"] and not entry["error"]:
            lines.append("  (no models reported; manual IDs still accepted)")
        if len(entry["models"]) > 50:
            lines.append(f"  … {len(entry['models']) - 50} more (use dropdown/filter)")
    return "\n".join(lines)

def _provider_key_status(name: str, cfg: dict) -> str:
    """Human-readable key state for the /providers listing."""
    envvar = cfg.get("api_key_env")
    if envvar and os.environ.get(envvar):
        return f"key: env {envvar}"
    if cfg.get("api_key_command"):
        return "key: cmd"
    if cfg.get("api_key"):
        return "key: set"
    if envvar:
        return f"key: ✗ — /providers key {name} <key> (or set {envvar})"
    return ""   # local endpoints without keys

def _select_provider(name: str) -> str:
    """Select a provider for subsequent turns and choose a usable model ref."""
    if name not in STATE.PROVIDERS:
        return f"ERROR: unknown provider '@{name}' (see /providers)"
    _providers.set_active_provider(name)
    STATE.ACTIVE_MODEL_OVERRIDE = ""
    cfg = STATE.PROVIDERS[name]
    if cfg.get("model"):
        STATE.MODEL = cfg["model"]
    elif STATE.MODEL.startswith("@"):
        # Do not let the old @other:model ref silently route back on next turn.
        STATE.MODEL = STATE.MODEL.partition(":")[2]
    model_note = STATE.MODEL or "(none — select with /models @%s:MODEL)" % name
    models, error = _providers.fetch_models_detail(name)
    lines = [f"active provider → @{name}; model → {model_note} (next turn)"]
    if error:
        lines.append(f"model list ERROR: {error}; manual IDs accepted")
    lines.extend(f"  @{name}:{mid}  (ctx {_fmt_ctx(ctx)})" for mid, ctx in models[:20])
    if not models and not error:
        lines.append("  (no models reported; manual IDs accepted)")
    return "\n".join(lines)

def cmd_providers(arg: str) -> str:
    """/providers [add <n> <url> [key] | key <n> <key> | default <n> | remove <n>]"""
    parts = arg.split()
    if not parts:
        lines = ["providers:"]
        configured = []
        catalog = []
        for name, cfg in STATE.PROVIDERS.items():
            is_builtin = name in BUILTIN_PROVIDERS and name not in STATE.USER_PROVIDERS
            row = (name, cfg, is_builtin)
            if name == STATE.ACTIVE_PROVIDER or not is_builtin or _provider_has_key(cfg):
                configured.append(row)
            else:
                catalog.append(row)
        configured.sort(key=lambda r: (0 if r[0] == STATE.ACTIVE_PROVIDER else 1, r[0]))
        catalog.sort(key=lambda r: r[0])
        for section, rows in (("configured / ready", configured), ("builtin catalog (needs key)", catalog)):
            if not rows:
                continue
            lines.append(f"  [{section}]")
            for name, cfg, is_builtin in rows:
                dot = "●" if name == STATE.ACTIVE_PROVIDER else ("★" if cfg.get("default") else " ")
                mark = " ← active" if name == STATE.ACTIVE_PROVIDER else (
                    " (default)" if cfg.get("default") else "")
                builtin = " [builtin]" if is_builtin else ""
                cached = STATE._MODELS_CACHE.get(name, (0, []))[1]
                mcount = f" [{len(cached)} models]" if cached else ""
                key = _provider_key_status(name, cfg)
                lines.append(f"  {dot} @{name:<13} {cfg.get('base_url'):<38} "
                             f"{key}{mcount}{mark}{builtin}")
        lines.append("usage: /providers <name> · pick · key <name> <api_key> ·"
                     " add <name> <base_url> [api_key] ·"
                     " default <name> · remove <name>")
        return "\n".join(lines)
    sub = parts[0]
    if len(parts) == 1 and sub in STATE.PROVIDERS:
        return _select_provider(sub)
    if sub == "key" and len(parts) >= 3:
        import copy
        name, key = parts[1], " ".join(parts[2:])
        if name not in STATE.PROVIDERS:
            return f"ERROR: unknown provider '@{name}'"
        # explicit inline key: preserve existing provider settings (api, max_tokens,
        # prompt_caching, timeout, capabilities, etc.) as a user override WITHOUT
        # env/command indirection so it wins over any indirection from the builtin entry
        cfg = copy.deepcopy({**STATE.USER_PROVIDERS.get(name, {}), **STATE.PROVIDERS[name]})
        cfg.pop("api_key_env", None)
        cfg.pop("api_key_command", None)
        cfg["api_key"] = key
        STATE._KEY_CMD_CACHE.pop(name, None)
        STATE.USER_PROVIDERS[name] = cfg
        STATE.PROVIDERS[name] = copy.deepcopy(cfg)
        _providers.save_providers()
        models = _providers.fetch_models(name, force=True)
        note = (f", {len(models)} models fetched" if models
                else " (could not fetch models — check the key)")
        return f"key set for @{name}{note}"
    if sub == "add" and len(parts) >= 3:
        name, url = parts[1], parts[2]
        key = parts[3] if len(parts) > 3 else ""
        if name == "env" or any(c in name for c in "@:/ \t"):
            return "ERROR: invalid provider name (no '@', ':' or spaces; 'env' is reserved)"
        if not url.startswith(("http://", "https://")):
            return "ERROR: base_url must start with http:// or https://"
        STATE.USER_PROVIDERS[name] = {"base_url": url, "api_key": key}
        STATE.PROVIDERS[name] = dict(STATE.USER_PROVIDERS[name])
        _providers.save_providers()
        selected = _select_provider(name)
        models = _providers.fetch_models(name, force=True)
        note = (f", {len(models)} models auto-fetched" if models
                else " (could not fetch models — check url/key)")
        return f"added @{name} → {url}{note}; {selected}"
    if sub == "default" and len(parts) == 2:
        if parts[1] not in STATE.PROVIDERS:
            return f"ERROR: unknown provider '@{parts[1]}'"
        for cfg in STATE.PROVIDERS.values():
            cfg.pop("default", None)
        for cfg in STATE.USER_PROVIDERS.values():
            cfg.pop("default", None)
        STATE.PROVIDERS[parts[1]]["default"] = True
        # persist the default flag (as a user override if it's a builtin)
        STATE.USER_PROVIDERS[parts[1]] = dict(STATE.PROVIDERS[parts[1]])
        _providers.save_providers()
        selected = _select_provider(parts[1])
        return (f"default provider → @{parts[1]} (active for this session and "
                f"at startup); {selected}")
    if sub == "remove" and len(parts) == 2:
        if parts[1] == "env":
            return "ERROR: the 'env' provider cannot be removed"
        if parts[1] not in STATE.PROVIDERS:
            return f"ERROR: unknown provider '@{parts[1]}'"
        was_active = parts[1] == STATE.ACTIVE_PROVIDER
        STATE._MODELS_CACHE.pop(parts[1], None)
        STATE.USER_PROVIDERS.pop(parts[1], None)
        if parts[1] in BUILTIN_PROVIDERS:
            STATE.PROVIDERS[parts[1]] = dict(BUILTIN_PROVIDERS[parts[1]])  # revert
            _providers.save_providers()
            if was_active:
                _providers.set_active_provider(_providers._default_provider())
                _select_provider(STATE.ACTIVE_PROVIDER)
                return (f"reverted @{parts[1]} to builtin "
                        f"(active → @{STATE.ACTIVE_PROVIDER})")
            return f"reverted @{parts[1]} to builtin"
        del STATE.PROVIDERS[parts[1]]
        _providers.save_providers()
        if was_active:
            _providers.set_active_provider(_providers._default_provider())
            _select_provider(STATE.ACTIVE_PROVIDER)
        return f"removed @{parts[1]}" + (f" (active → @{STATE.ACTIVE_PROVIDER})" if was_active else "")
    return ("usage: /providers key <name> <api_key> ·"
            " add <name> <base_url> [api_key] ·"
            " default <name> · remove <name>")

def cmd_mcps(arg: str) -> str:
    """/mcps [list | <server> | reconnect [name]] — live MCP status, tool list, or reconnect."""
    parts = arg.split()
    caps = _core.current_capabilities()
    live_by_name = {srv.name: (srv, schemas, disp) for srv, schemas, disp in caps.mcp}
    configured = _mcp.load_mcp_config()
    if parts and parts[0] == "reconnect":
        if len(parts) > 1 and parts[1] not in (set(live_by_name) | set(configured)):
            return f"ERROR: unknown MCP server '{parts[1]}'"
        return _core.reload_capabilities("mcp")
    if parts and parts[0] != "list":
        target = parts[0]
        if target in live_by_name:
            srv, schemas, disp = live_by_name[target]
            alive = isinstance(srv, _mcp.HttpMcpServer) or (srv.proc is not None and srv.proc.poll() is None)
            tr = "http" if isinstance(srv, _mcp.HttpMcpServer) else ("running" if alive else "stopped")
            lines = [f"MCP server '{target}': ● {tr} · {len(schemas)} tool(s) · timeout {srv.timeout}s"]
            for s in schemas:
                fn = s["function"]
                remote = disp.get(fn["name"], fn["name"])
                desc = (fn.get("description") or "").splitlines()[0][:80] if fn.get("description") else ""
                lines.append(f"  {fn['name']} (remote: {remote})" + (f" — {desc}" if desc else ""))
            return "\n".join(lines)
        if target in configured:
            scfg = configured[target]
            st = "disabled" if scfg.get("enabled") is False else "disconnected (failed or not loaded; try /mcps reconnect)"
            return f"MCP server '{target}': ○ {st}\n  config: {json.dumps(scfg)}"
        return f"ERROR: unknown MCP server '{target}' (use /mcps to list all)"
    untrusted_proj = (((STATE.CWD / ".indiecode" / "mcp.json").is_file() or (STATE.CWD / ".my-harness" / "mcp.json").is_file())
                      and not _permissions.is_trusted(STATE.CWD))
    if not live_by_name and not configured:
        note = " (untrusted project mcp.json skipped — run /trust, then /reload mcp)" if untrusted_proj else ""
        return f"no MCP servers connected or configured (add ~/.indiecode/mcp.json, then /reload mcp){note}"
    lines = [f"MCP servers ({len(live_by_name)} connected):"]
    for name in sorted(live_by_name):
        server, schemas, disp = live_by_name[name]
        alive = isinstance(server, _mcp.HttpMcpServer) or (server.proc is not None and server.proc.poll() is None)
        transport = "http" if isinstance(server, _mcp.HttpMcpServer) else ("running" if alive else "stopped")
        tnames = ", ".join(sorted(disp.values())[:6])
        more = f" (+{len(disp) - 6} more)" if len(disp) > 6 else ""
        lines.append(f"  ● {name:<14} {transport:<8} · {len(schemas)} tool(s)"
                     + (f": {tnames}{more}" if tnames else "")
                     + f"  (timeout {server.timeout}s)")
    for name, scfg in sorted(configured.items()):
        if name in live_by_name:
            continue
        st = "disabled" if scfg.get("enabled") is False else "disconnected"
        lines.append(f"  ○ {name:<14} {st} (configured in mcp.json)")
    if untrusted_proj:
        lines.append("  ! project mcp.json skipped (untrusted — run /trust then /mcps reconnect)")
    lines.append("inspect tools: /mcps <server> · reconnect: /mcps reconnect [name]")
    return "\n".join(lines)

def cmd_skills(arg: str) -> str:
    """/skills [list | reload | show <name> | <name-or-filter>]"""
    arg_s = arg.strip()
    if arg_s == "reload":
        return _core.reload_capabilities("skills")
    skills = _core.discover_skills()
    if not skills:
        return "no skills found (add SKILL.md under ~/.indiecode/skills/ or .indiecode/skills/, then /skills reload)"
    if not arg_s or arg_s == "list":
        lines = [f"discovered skills ({len(skills)}):"]
        for s in skills:
            scope = s.get("scope", "user")
            trust = "" if s.get("trusted", True) else ", UNTRUSTED"
            desc = s.get("description") or "(no description)"
            lines.append(f"  {s['name']:<18} [{scope}{trust}]  {desc}  ({s['path']})")
        lines.append("show: /skills <name> · filter: /skills <query> · reload: /skills reload")
        return "\n".join(lines)
    target = arg_s[5:].strip() if arg_s.startswith("show ") else arg_s
    for s in skills:
        if s["name"] == target:
            return _core.tool_skill(target)
    low = target.lower()
    matched = [s for s in skills if low in s["name"].lower() or low in s.get("description", "").lower()]
    if not matched:
        return f"no skills matching '{target}' (have: {', '.join(s['name'] for s in skills)})"
    lines = [f"skills matching '{target}' ({len(matched)}):"]
    for s in matched:
        scope = s.get("scope", "user")
        lines.append(f"  {s['name']:<18} [{scope}]  {s.get('description') or '(no description)'}")
    lines.append("show full skill: /skills <exact-name>")
    return "\n".join(lines)

def cmd_hooks(arg: str) -> str:
    """/hooks [list|reload] — show active lifecycle hooks from plugins and hooks.json."""
    arg_s = arg.strip().lower()
    if arg_s == "reload":
        return _core.reload_capabilities("hooks")
    reg = _core.current_capabilities().plugins
    if not reg.hook_meta:
        return ("no lifecycle hooks registered\n"
                "add hooks via ~/.indiecode/hooks.json, .indiecode/hooks.json (trusted), "
                "or plugins/*.py (reg.add_hook)\n"
                f"events: {', '.join(_core.HOOK_EVENTS)}")
    by_event: dict = {}
    for ev, label in reg.hook_meta:
        by_event.setdefault(ev, []).append(label)
    lines = [f"active lifecycle hooks ({len(reg.hook_meta)}):"]
    for ev in _core.HOOK_EVENTS:
        items = by_event.get(ev, [])
        if items:
            lines.append(f"  {ev} ({len(items)}):")
            for lbl in items:
                lines.append(f"    - {lbl}")
    lines.append("reload: /hooks reload")
    return "\n".join(lines)

def cmd_agents(arg: str, session) -> str:
    """/agents [name] — REPL: table of subagents, or dump one's output log."""
    with STATE.SUBAGENT_REGISTRY_LOCK:
        snapshot = [dict(v) for v in STATE.SUBAGENT_REGISTRY.values()]
    if not arg:
        if not snapshot:
            return ("no subagents this session yet — spawn some with the task tool "
                    "(/agents <name> later shows their output; the TUI also gets "
                    "a per-agent view)")
        lines = ["subagents this session:"]
        for v in snapshot:
            lines.append(f"  {v['name']:<14} {v.get('status', '?'):<8} "
                         f"model={v.get('model', '?'):<28} r{v.get('rounds', 0):<3} "
                         f"last: {v.get('last', '')[:60]}")
        if STATE.SUBAGENT_DEFS:
            lines.append(f"profiles in subagents.json: {', '.join(sorted(STATE.SUBAGENT_DEFS))}")
        lines.append("usage: /agents <name> to view its output log")
        return "\n".join(lines)
    if arg == "main":
        return "(in the TUI, /agents main returns to the main conversation view)"
    for v in snapshot:
        if v["name"] == arg:
            out = [f"=== {v['name']} — {v.get('status')} · model={v.get('model')} · "
                   f"{v.get('rounds', 0)} round(s) ==="]
            for kind, detail in v.get("events", []):
                if kind == "tool":
                    out.append(f"⚙ {detail}")
                elif kind == "result":
                    first = detail.split("\n")[0][:120]
                    out.append(f"   ↳ {first}")
            if v.get("result"):
                out.append("--- final report ---")
                out.append(v["result"])
            return "\n".join(out)
    return f"ERROR: no subagent named '{arg}' (see /agents)"

def _osc52_copy(text: str) -> bool:
    """Copy text to the system clipboard via OSC 52 (works over SSH, zero deps).
    Sanitized to plain text (no control chars) to prevent clipboard escape injection."""
    if not sys.stdout.isatty():
        return False
    clean = "".join(c if (c >= " " or c in "\n\t") else "?" for c in text)
    b64 = base64.b64encode(clean.encode("utf-8", "replace")).decode("ascii")
    sys.stdout.write(f"\x1b]52;c;{b64}\x07")
    sys.stdout.flush()
    return True

def _extract_last_code_block(text: str) -> str | None:
    blocks = re.findall(r"```[^\n]*\n(.*?)```", text, re.DOTALL)
    return blocks[-1].rstrip("\n") if blocks else None

def cmd_copy(arg: str, session) -> str:
    """/copy [last|code] — copy last assistant reply or fenced code block."""
    mode = (arg or "last").strip().lower()
    if mode not in ("last", "code"):
        return "usage: /copy [last|code]"
    last_reply = ""
    for m in reversed(session.messages):
        if m.get("role") == "assistant":
            txt = _core.message_text(m.get("content")).strip()
            if txt:
                last_reply = txt
                break
    if not last_reply:
        return "nothing to copy yet (no assistant reply in session)"
    payload = _extract_last_code_block(last_reply) if mode == "code" else last_reply
    if payload is None:
        return "no fenced code block found in the last assistant reply"
    copied = _core._osc52_copy(payload)
    suffix = " (OSC 52)" if copied else " (non-TTY; OSC 52 skipped)"
    return f"copied {len(payload)} chars ({mode}){suffix}"

_AT_FILES_CACHE = (None, False, 0.0, [])  # (cwd, include_dotfiles, monotonic_ts, [(rel, sz_s), ...])

def _cached_repo_files(include_dotfiles: bool, force: bool = False) -> list:
    global _AT_FILES_CACHE
    now = time.monotonic()
    c_cwd, c_dot, c_ts, c_items = _AT_FILES_CACHE
    if not force and c_cwd == STATE.CWD and c_dot == include_dotfiles and (now - c_ts) < 10.0:
        return c_items
    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"}
    items = []
    try:
        scanned = 0
        for root, dirs, files in os.walk(STATE.CWD):
            dirs[:] = sorted(d for d in dirs if d not in skip_dirs and (include_dotfiles or not d.startswith(".")))
            for fn in sorted(files):
                if not include_dotfiles and fn.startswith("."):
                    continue
                scanned += 1
                if scanned > 1500:
                    break
                full = Path(root) / fn
                try:
                    rel = str(full.relative_to(STATE.CWD))
                except ValueError:
                    continue
                try:
                    info = full.lstat()
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    sz = info.st_size
                    sz_s = f"{sz // 1024}KB" if sz >= 1024 else f"{sz}B"
                except OSError:
                    continue
                items.append((rel, sz_s))
            if scanned > 1500:
                break
    except OSError:
        pass
    _AT_FILES_CACHE = (STATE.CWD, include_dotfiles, now, items)
    return items


def _file_reference(relative):
    if '"' in relative or not relative.isprintable():
        return None
    if relative in STATE.SUBAGENT_DEFS:
        relative = f"./{relative}"
    if re.fullmatch(r"[\w./\-]+", relative):
        return f"@{relative} "
    return f'@"{relative}" '


def _at_file_menu_items(buffer: str, cursor: int) -> list:
    """When typing `@...` inside a normal prompt, offer defined subagent
    profiles first (`@<agent>`) followed by fuzzy repo file completions."""
    if buffer.startswith("/"):
        return []
    before = buffer[:max(0, min(cursor, len(buffer)))]
    m = re.search(r"(?:^|\s)@([\w./\-]*)$", before)
    if not m:
        return []
    query = m.group(1)
    token_start = m.start(1) - 1  # index of '@'
    after = buffer[len(before):]
    q_low = query.lower()
    agent_items = []
    for aname, prof in sorted(STATE.SUBAGENT_DEFS.items()):
        if not q_low or q_low in aname.lower():
            desc_parts = ["agent"]
            if prof.get("model"):
                desc_parts.append(str(prof["model"]))
            if prof.get("description"):
                desc_parts.append(str(prof["description"])[:40])
            completion = buffer[:token_start] + f"@{aname} " + after.lstrip(" ")
            agent_items.append((completion, f"@{aname}", " · ".join(desc_parts)))
    matches = []
    for rel, sz_s in _cached_repo_files(include_dotfiles=q_low.startswith(".")):
        if not q_low or q_low in rel.lower():
            reference = _file_reference(rel)
            if reference is None:
                continue
            completion = buffer[:token_start] + reference + after.lstrip(" ")
            rank = (0 if rel.lower().startswith(q_low) else 1, len(rel), rel)
            matches.append((rank, (completion, f"@{rel}", sz_s)))
    matches.sort(key=lambda r: r[0])
    return agent_items + [item for _, item in matches[:max(1, 30 - len(agent_items))]]

def _revoke_project_trust(session, say):
    STATE.SESSION_TRUST = False
    if session is not None:
        session.trusted = False
    try:
        _permissions.set_trusted(STATE.CWD, False)
    except OSError as e:
        say(f"ERROR: could not save trust revocation: {_redact(e)}")
    try:
        caps = _core.build_capabilities()
    except Exception as e:
        # Do not retain a trusted snapshot if an unrelated configuration fails.
        caps = _core.CapabilitySnapshot(
            dict(_core.BASE_TOOLS), list(_core.BASE_TOOL_SCHEMAS),
            _core.PluginRegistry(), [], "You are a coding agent running inside indiecode.")
        say(f"ERROR: could not reload integrations: {_redact(e)}")
    _core.install_capabilities(caps)
    say(f"revoked trust for: {STATE.CWD}")


def handle_command(line: str, session: "Session", say=None) -> "tuple | None":
    """Single slash-command dispatcher shared by the readline REPL (fresh and
    --resume sessions) and the TUI. `say` defaults to print; the TUI passes
    self._info. Returns None to continue, or a tuple for the caller to act
    on: ("quit", None) or ("new", fresh_session)."""
    say = say or (lambda msg: print(msg))
    parts = line.split(maxsplit=1)
    if not parts:
        return None
    cmd, *args = parts
    arg = args[0].strip() if args else ""
    if cmd == "/quit":
        return ("quit", None)
    if cmd == "/mode":
        from .policy import active_profile
        if arg in ("edit", "yolo") and active_profile().read_only:
            say("Workspace policy requires plan mode")
            return None
        if arg in ("plan", "edit", "yolo"):
            STATE.MODE = arg
            STATE.PERMISSIONS["mode"] = arg
            say(f"mode -> {arg}")
        else:
            say(f"current mode: {STATE.PERMISSIONS.get('mode', STATE.MODE)} "
                "(usage: /mode plan|edit|yolo)")
    elif cmd == "/think":
        arg = arg.lower()
        if arg in ("on", "true", "1"):
            STATE.SHOW_REASONING = True
        elif arg in ("off", "false", "0"):
            STATE.SHOW_REASONING = False
        say(f"reasoning display: {'on' if STATE.SHOW_REASONING else 'off'} (effort: {STATE.REASONING_EFFORT or 'default'})")
    elif cmd == "/effort":
        arg = arg.lower()
        if arg in REASONING_EFFORT_LEVELS:
            STATE.REASONING_EFFORT = arg
            say(f"thinking effort -> {STATE.REASONING_EFFORT}")
        elif arg in ("default", "auto"):
            STATE.REASONING_EFFORT = ""
            say("thinking effort -> default")
        else:
            say(f"current thinking effort: {STATE.REASONING_EFFORT or 'default'} "
                "(usage: /effort low|medium|high|xhigh|none|default)")
    elif cmd == "/codemode":
        arg = arg.lower()
        if arg in ("on", "only", "off"):
            STATE.CODEMODE = arg
            say(f"codemode -> {STATE.CODEMODE}")
        else:
            say(f"current codemode: {STATE.CODEMODE} (usage: /codemode on|only|off)")
    elif cmd == "/trust":
        parts = arg.strip().split()
        sub = parts[0].lower() if parts else ""
        if sub == "prune":
            pruned = _permissions.prune_trust_store()
            say(f"pruned {len(pruned)} stale/expired trust entries" if pruned else "trust store is clean")
        elif sub == "revoke":
            _revoke_project_trust(session, say)
        elif sub == "ttl":
            if len(parts) < 2:
                say("usage: /trust ttl <days>")
            else:
                try:
                    days = float(parts[1])
                    if not (days > 0) or days == float("inf"):
                        raise ValueError
                except ValueError:
                    say("usage: /trust ttl <positive_days>")
                else:
                    try:
                        _permissions.set_trusted(STATE.CWD, True, ttl_days=days)
                    except (PermissionError, OSError) as e:
                        say(f"ERROR: {_redact(e)}")
                    else:
                        say(f"trusted project for {days:g}d: {STATE.CWD} (persisted to {STATE.TRUST_FILE})")
        else:
            try:
                _permissions.set_trusted(STATE.CWD, True)
            except (PermissionError, OSError) as e:
                say(f"ERROR: {_redact(e)}")
            else:
                say(f"trusted project: {STATE.CWD} (persisted to {STATE.TRUST_FILE})")
    elif cmd == "/about":
        say(_about_info(session))
    elif cmd == "/context":
        say("\n".join(context_report(session)))
    elif cmd == "/status":
        say("\n".join(status_report(session)))
    elif cmd == "/palette":
        say("\n".join(f"{name:<12} {description}" for name, (description, _) in COMMAND_SPECS.items()
                      if arg.casefold() in f"{name} {description}".casefold()))
    elif cmd == "/files":
        matches = [f"{rel}  {size}" for rel, size in _cached_repo_files(arg.startswith("."))
                   if arg.casefold() in rel.casefold()]
        say("\n".join(matches[:25]) if matches else "No matching files.")
    elif cmd == "/history":
        try:
            lines = _read_history_lines(STATE.HARNESS_HOME / "history")
        except OSError:
            lines = []
        matches = [line.rstrip() for line in reversed(lines) if arg.casefold() in line.casefold()]
        say("\n".join(matches[:20]) if matches else "No matching prompts.")
    elif cmd == "/bandwidth":
        say("TUI usage: /bandwidth low|normal")
    elif cmd == "/shell":
        if arg:
            try:
                say(run_shell(arg).text)
            except KeyboardInterrupt:
                say("[aborted]")
        else:
            say("Usage: /shell COMMAND")
    elif cmd == "/branch":
        if arg:
            say("Usage: /branch")
            return None
        try:
            branch = _branch_session(session)
        except (OSError, ValueError, RuntimeError) as e:
            say(f"ERROR: {_redact(e)}")
            return None
        session.close()
        _subagents._clear_finished_subagents()
        return ("branch", branch)
    elif cmd == "/sessions":
        if arg and arg.split()[0] not in ("gc", "search", "export", "pick"):
            try:
                resumed = _switch_session(arg, session)
            except (OSError, ValueError, RuntimeError) as e:
                say(f"ERROR: {_redact(e)}")
                return None
            if resumed is session:
                say(f"already in session {session.path.stem}")
                return None
            session.close()
            return ("resume", resumed)
        say(_sessions.cmd_sessions("" if arg == "pick" else arg, session))
    elif cmd == "/reload":
        say(_core.reload_capabilities(arg or "all"))
    elif cmd == "/mcps":
        say(cmd_mcps(arg))
    elif cmd == "/skills":
        say(cmd_skills(arg))
    elif cmd == "/hooks":
        say(cmd_hooks(arg))
    elif cmd == "/models":
        say(cmd_models(arg, session))
    elif cmd == "/model":
        say(cmd_model(arg, session))
    elif cmd == "/providers":
        say(cmd_providers(arg))
    elif cmd == "/perms":
        say(_permissions.perms_report())
    elif cmd == "/agents":
        say(cmd_agents(arg, session))
    elif cmd == "/rewind":
        say(cmd_rewind(arg, session))
    elif cmd == "/changes":
        say(cmd_changes(session))
    elif cmd == "/copy":
        say(cmd_copy(arg, session))
    elif cmd == "/compact":
        # passing the session persists the compaction entry (fixes the TUI
        # path, which previously never wrote it — lost on --resume)
        session.messages[:] = _core.maybe_compact(session.messages, session)
        say(f"compacted; ~{_core.estimate_tokens(session.messages)} tokens now")
    elif cmd == "/init":
        try:
            say(cmd_init())
        except Exception as e:
            say(f"[error: {type(e).__name__}: {e}]")
    elif cmd == "/new":
        session.close()
        _subagents._clear_finished_subagents()
        session = _sessions.Session()
        say(f"new session: {session.path}")
        return ("new", session)
    else:
        custom = discover_custom_commands().get(cmd)
        if custom is not None:
            return ("prompt", _expand_custom_command(custom, arg))
        say("unknown command")
    return None

def repl(session: "Session | None" = None):
    """Readline REPL. Also serves --resume: the same loop, same commands."""
    readline = setup_readline()
    if session is None:
        print(banner())
        session = _sessions.Session()
        print(f"session: {session.path}\n")
    while True:
        try:
            user = input(_status_prompt(session)).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not user:
            continue
        if readline is not None and not _skip_history(user):
            readline.add_history(user)
        if user.startswith("/"):
            res = handle_command(user, session)
            if res is None:
                continue
            action, payload = res
            if action == "quit":
                break
            if action in ("new", "resume", "branch"):
                session = payload
                if action in ("resume", "branch"):
                    print(f"{'branched' if action == 'branch' else 'resumed'} {session.path}")
                continue
            if action == "prompt":
                user = payload
            else:
                continue
        user_content = _core.make_user_message(user)
        session.messages.append({"role": "user", "content": user_content})
        session.append({"type": "message", "message": {"role": "user", "content": user_content}})
        print("agent> ", end="", flush=True)
        try:
            _core.run_turn(session.messages, session)
        except KeyboardInterrupt:
            print("\n[interrupted]")
        except Exception as e:
            print(f"\n[error: {type(e).__name__}: {e}]", file=sys.stderr)
    session.close()
    print("bye")

# ================================================================ TUI
# Full-screen terminal UI. Raw ANSI + termios, stdlib only. Recreates the
# tui-chat aesthetic: dark theme, streaming transcript with a thinking
# shimmer, input strip, and a status footer.
#
# Architecture: the main thread runs the render loop + input handling; a
# worker thread runs the agent loop. They communicate through a queue
# (worker -> main events) plus an abort event / steering queue (main ->
# worker). The transcript is only mutated by the main thread, so display
# state needs no locks.

TUI_THEME = {
    "bg": "#0a0a0a", "raised": "#141414", "panel": "#111111", "chip": "#1c1c1c",
    "fg": "#ededed", "second": "#a1a1a1", "tert": "#6b6b6b", "thumb": "#2a2a2a",
    "accent": "#3291ff", "green": "#3ecf8e", "red": "#ff6166", "yellow": "#f5a623",
    "purple": "#b794f6",
}
RESET_ALL = "\x1b[0m"


__all__ = [n for n in globals() if not n.startswith("__") and n not in {"base64", "json", "os", "re", "sys", "time", "Path", "STATE"}]
