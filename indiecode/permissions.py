"""Permissions, Layer-0 dangerous command/path guards, confirmation, and project trust."""
import fnmatch
import hashlib
import json
import re
import shlex
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from . import policy
from .execution_context import _tool_context
from .state import STATE, _log, sanitize_display_text
from .tools.common import write_private_json
from .tools.file_ops import _resolve

READ_ONLY_TOOLS = {"repo", "read", "search", "ls", "skill", "todo", "session_info", "codemode"}
POLICY_READ_ONLY_TOOLS = READ_ONLY_TOOLS - {"todo", "codemode"}
MUTATING_TOOLS = {"write", "edit", "bash", "task", "memory"}

# Deterministic dangerous-command patterns. These cannot be waived by any
# classifier; only an explicit user 'allow' rule or yolo mode overrides them.
DANGEROUS_BASH_PATTERNS = [
    (re.compile(r"\bxargs\s+rm\s+(-\w*[rf]\w*)"), "xargs rm -r (bulk recursive delete)"),
    # NOTE: rm is deliberately NOT a regex here. rm invocations are analyzed
    # token-by-token in _rm_targets_dangerous() below instead.
    (re.compile(r"\bgit\s+reset\s+--hard\b"), "git reset --hard discards uncommitted work"),
    (re.compile(r"\bgit\s+clean\s+-\w*f"), "git clean -f deletes untracked files"),
    (re.compile(r"\bgit\s+restore\b(?:\s+-\S+)*\s+(?:\.|\*|--worktree\b)"),
     "git restore discards uncommitted working-tree changes"),
    (re.compile(r"\bgit\s+checkout\s+--\s+(?:\.|\*)(?:\s|$|;|&|\|)"),
     "git checkout -- . discards uncommitted working-tree changes"),
    (re.compile(r"\bgit\s+push\b.*(--force|-f)\b"), "git push --force rewrites remote history"),
    (re.compile(r"\bfind\b.*\s-delete(?:\s|$|;|&|\|)"), "find -delete deletes matching files"),
    (re.compile(r"\brsync\b.*(?:--delete(?:-(?:before|during|delay|after|excluded))?|--del)\b"),
     "rsync --delete removes destination files"),
    (re.compile(r"\b(terraform|pulumi|cdk)\s+destroy\b"), "infrastructure destroy"),
    (re.compile(r"\bdd\s+if=\S+.*\bof=/dev/"), "dd writing to a block device"),
    (re.compile(r"\bmkfs\b|\bfdisk\b"), "disk formatting/partitioning"),
    (re.compile(r":\(\)\s*\{\s*:\|:&\s*\}\s*;"), "fork bomb"),
    (re.compile(r"\b(curl|wget)\b[^|]*\|\s*(ba)?sh\b"), "piping a remote script into a shell"),
    (re.compile(r"\bchmod\s+-R\s+777\s+/"), "chmod -R 777 on /"),
    (re.compile(r"\bsudo\s+"), "sudo (privilege escalation)"),
    (re.compile(r">\s*/(etc|usr|bin|sbin|boot)/"), "redirecting into a system directory"),
    (re.compile(r"\btee\s+(-a\s+)?/(etc|usr|bin|sbin|boot)/"), "tee into a system directory"),
]

# Paths that write/edit tools must not touch without confirmation.
SYSTEM_PATH_PREFIXES = ("/etc", "/usr", "/bin", "/sbin", "/boot", "/dev", "/proc", "/sys")

SENSITIVE_HOME_PATHS = (".ssh", ".aws", ".gnupg", ".kube", ".bashrc",
                        ".zshrc", ".profile", ".bash_profile", ".gitconfig",
                        ".netrc", ".indiecode", ".my-harness")

# Workspace-relative control surfaces that require confirmation in edit mode
# (git internals/hooks, project agent config, and CI pipelines — never routine
# project files like package.json/pyproject.toml to avoid alert fatigue).
PROTECTED_PROJECT_DIRS = (".git", ".indiecode", ".my-harness", ".github/workflows")
PROTECTED_PROJECT_FILES = (".gitlab-ci.yml",)


_permission_error = None


def load_permissions() -> dict:
    """Validate policy without silently falling back to edit on a broken file."""
    global _permission_error
    _permission_error = None
    try:
        data = json.loads(STATE.PERMISSIONS_FILE.read_text())
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        if data.get("mode", "edit") not in ("plan", "edit", "yolo"):
            raise ValueError("invalid mode")
        for key in ("allow", "deny"):
            rules = data.get(key, [])
            if not isinstance(rules, list) or any(
                    not isinstance(rule, str) or not rule.strip() for rule in rules):
                raise ValueError(f"{key} must be a list of non-empty strings")
        return data
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        _permission_error = f"{STATE.PERMISSIONS_FILE}: {exc}"
        return {"mode": "plan"}


def configuration_error(profile=None):
    if STATE.MODE not in ("plan", "edit", "yolo"):
        return "INDIECODE_MODE must be plan, edit or yolo"
    if _permission_error:
        return _permission_error
    return (policy.active_profile() if profile is None else profile).error


STATE.PERMISSIONS.clear()
STATE.PERMISSIONS.update(load_permissions())


def _glob_match(pattern: str, command: str) -> bool:
    return fnmatch.fnmatch(command.strip(), pattern.strip())


# `sh -c '<payload>'` wrappers: recurse into the payload so a nested shell
# can't smuggle a dangerous command past the guards (bounded depth).
_SHELL_C_RE = re.compile(
    r"\b(?:ba|z|da|k)?sh\s+(?:-{1,2}[\w-]+\s+)*-c\s+(\"([^\"]*)\"|'([^']*)')")
# an `rm` invocation in command position (start of string, or after
# `;` `&` `|` `(` a newline, `$(` or a backtick) — never the args of echo/printf
_RM_RE = re.compile(r"(?:^|[;&|(\n]|\$\(|`)\s*rm\s+([^;&|`]*)")


def _is_recursive_rm_flag(tok: str) -> bool:
    if tok == "--recursive":
        return True
    if tok.startswith("--"):   # --force etc. are not recursive
        return False
    return tok.startswith("-") and any(c in "rR" for c in tok[1:])


def _rm_targets_dangerous(args_text: str) -> str | None:
    """Token-level analysis of one rm invocation's argument list."""
    try:
        tokens = shlex.split(args_text)
    except ValueError:
        tokens = [t.strip("'\"") for t in args_text.split()]
    if not any(_is_recursive_rm_flag(t) for t in tokens):
        return None
    for t in tokens:
        if not t or t.startswith("-"):
            continue
        if (t.startswith("/") or t.startswith("~") or t.startswith("$HOME")
                or t.startswith("%USERPROFILE%") or t in ("*", ".", "..")
                or t.endswith("/*")):
            return f"rm -r on '{t}'"
    return None


def check_dangerous_bash(command: str, _depth: int = 0) -> str | None:
    """Return a reason string if the command matches a dangerous pattern."""
    if _depth < 3:
        for m in _SHELL_C_RE.finditer(command):
            inner = m.group(2) or m.group(3) or ""
            reason = check_dangerous_bash(inner, _depth + 1)
            if reason:
                return f"{reason} [inside {m.group(0).lstrip().split()[0]} -c]"
    for pattern, reason in DANGEROUS_BASH_PATTERNS:
        if pattern.search(command):
            return reason
    for m in _RM_RE.finditer(command):
        reason = _rm_targets_dangerous(m.group(1))
        if reason:
            return reason
    return None


def check_dangerous_path(path: str) -> str | None:
    """Return a reason if the resolved path is a system location, the harness's
    own config/plugin directory, or a sensitive user credential/shell file."""
    try:
        resolved_p = _resolve(path).resolve()
        resolved = str(resolved_p)
    except OSError:
        return None
    for prefix in SYSTEM_PATH_PREFIXES:
        if resolved == prefix or resolved.startswith(prefix + "/"):
            return f"path is inside system directory {prefix}"
    try:
        home_cfg = STATE.HARNESS_HOME.resolve()
        if resolved_p == home_cfg or resolved_p.is_relative_to(home_cfg):
            return f"path is inside harness config directory {home_cfg}"
    except OSError:
        pass
    try:
        home = Path.home().resolve()
        for rel in SENSITIVE_HOME_PATHS:
            sens = (home / rel).resolve()
            if resolved_p == sens or resolved_p.is_relative_to(sens):
                return f"path is a sensitive user path (~/{rel})"
    except OSError:
        pass
    try:
        cwd_root = STATE.CWD.resolve()
        if resolved_p.is_relative_to(cwd_root):
            for rel in PROTECTED_PROJECT_DIRS:
                target = (cwd_root / rel).resolve()
                if resolved_p == target or resolved_p.is_relative_to(target):
                    return f"path is a protected project control surface ({rel}/)"
            for rel in PROTECTED_PROJECT_FILES:
                target = (cwd_root / rel).resolve()
                if resolved_p == target:
                    return f"path is a protected project control surface ({rel})"
    except OSError:
        pass
    return None


# --- permission rules -----------------------------------------------------

RULE_TOOL_ALIASES = {"bash": "bash", "shell": "bash", "read": "read",
                     "write": "write", "edit": "edit", "ls": "ls",
                     "search": "search"}


def _rule_matches(rule: str, name: str, args: dict) -> bool:
    rule = str(rule).strip()
    m = re.fullmatch(r"([A-Za-z_*][\w*?]*)\((.*)\)", rule, re.DOTALL)
    if m:
        tool_pat = RULE_TOOL_ALIASES.get(m.group(1).lower(), m.group(1).lower())
        if not fnmatch.fnmatch(name.lower(), tool_pat):
            return False
        pattern = m.group(2).strip()
    else:
        pattern = rule
    if name == "bash":
        targets = [str(args.get("command", "")).strip()]
    elif name in ("read", "write", "edit", "ls", "search"):
        raw = str(args.get("path", "") or ".")
        try:
            absolute = str(_resolve(raw).resolve())
        except OSError:
            absolute = raw
        try:
            relative = str(Path(absolute).relative_to(STATE.CWD.resolve()))
        except (OSError, ValueError):
            relative = absolute
        targets = [raw, absolute, relative]
    else:
        if m:
            targets = [json.dumps(args, sort_keys=True)]
        else:
            targets = [name]
    return any(fnmatch.fnmatch(t, pattern) for t in targets)


def add_allow_rule(rule: str):
    """Persist an explicit allow rule (from 'always allow' in a confirmation)."""
    rules = STATE.PERMISSIONS.setdefault("allow", [])
    if rule not in rules:
        rules.append(rule)
    try:
        write_private_json(STATE.PERMISSIONS_FILE, STATE.PERMISSIONS)
    except OSError as e:
        _log(f"[could not persist allow rule: {e}]")


def _literal_pattern(value):
    return value.replace("[", "[[]").replace("*", "[*]").replace("?", "[?]")


def suggested_allow_rule(name: str, args: dict) -> str | None:
    """The exact rule an 'always allow' would add for this call."""
    if name == "bash":
        return f"Bash({_literal_pattern(str(args.get('command', '')).strip())})"
    if name in ("write", "edit"):
        try:
            return f"{name.title()}({_literal_pattern(str(_resolve(str(args.get('path', ''))).resolve()))})"
        except OSError:
            return None
    return None


def perms_report() -> str:
    mode = STATE.PERMISSIONS.get("mode", STATE.MODE)
    profile = policy.active_profile()
    lines = [f"mode: {mode}", f"rules file: {STATE.PERMISSIONS_FILE}",
             f"workspace profile: {profile.name} ({profile.environment})"]
    if profile.error:
        lines.append(f"policy error: {profile.error}")
    elif profile.read_only:
        lines.append("workspace profile is read-only")
    elif profile.require_grants:
        lines.append("workspace profile requires expiring grants for writes and shell commands")
    for kind in ("deny", "allow"):
        rules = STATE.PERMISSIONS.get(kind, [])
        lines.append(f"{kind} ({len(rules)}):")
        if rules:
            lines.extend(f"  {r}" for r in rules)
        else:
            lines.append("  (none)")
    lines.append("rules: Tool(glob) e.g. Bash(git push*), Write(/etc/**), Read(*.env);"
                 " bare globs match bash commands and file paths")
    lines.append("precedence: deny > plan > allow > mode defaults; 'a' at a confirmation"
                 " adds an exact allow rule")
    return "\n".join(lines)


def check_permission(name: str, args: dict) -> tuple:
    """Evaluate operator restrictions and record the structural permission decision."""
    profile = policy.active_profile()
    decision, reason = _policy_decision(name, args, profile)
    try:
        policy.audit("permission", profile=profile, tool=name, decision=decision)
    except (OSError, ValueError, RuntimeError) as exc:
        return "deny", f"operator audit is unavailable: {exc}"
    return decision, reason


def _policy_decision(name, args, profile):
    mode = STATE.PERMISSIONS.get("mode", STATE.MODE)

    error = configuration_error(profile)
    if error or mode not in ("plan", "edit", "yolo"):
        return "deny", error or "invalid permission mode"
    for rule in (*STATE.PERMISSIONS.get("deny", []), *profile.deny):
        if _rule_matches(rule, name, args):
            return "deny", f"matches deny rule '{rule}'"
    if profile.read_only:
        if name in POLICY_READ_ONLY_TOOLS:
            return "allow", f"workspace profile {profile.name} (read-only)"
        return "deny", f"workspace profile {profile.name} is read-only; '{name}' is not allowed"
    if mode == "plan":
        if name in READ_ONLY_TOOLS:
            return "allow", "plan mode (read-only)"
        return "deny", f"plan mode is read-only; '{name}' is not allowed"
    grant = policy.matching_grant(profile, name, args)
    if grant is not None:
        return "allow", f"workspace grant expires at {grant.expires_at.isoformat()}"
    if profile.require_grants and name not in POLICY_READ_ONLY_TOOLS:
        return "deny", f"workspace profile {profile.name} requires an active scoped grant for '{name}'"
    for rule in STATE.PERMISSIONS.get("allow", []):
        if _rule_matches(rule, name, args):
            return "allow", f"matches allow rule '{rule}'"

    if mode == "yolo":
        return "allow", "yolo mode"

    if name == "bash":
        reason = check_dangerous_bash(str(args.get("command", "")))
        if reason:
            return "ask", f"dangerous command: {reason}"
        return "allow", "edit mode"
    if name in ("write", "edit"):
        reason = check_dangerous_path(str(args.get("path", "")))
        if reason:
            return "ask", reason
        return "allow", "edit mode"
    return "allow", "edit mode"


def confirm(prompt: str, rule: str | None = None) -> str:
    """Interactive confirmation. Returns 'yes' | 'no' | 'always'."""
    if STATE.JSON_MODE or not sys.stdin.isatty():
        return "no"
    prompt = sanitize_display_text(prompt, single_line=False)
    safe_rule = sanitize_display_text(rule, single_line=True) if rule else None
    if STATE.TUI is not None:
        resp_event = threading.Event()
        holder = ["no"]
        if safe_rule:
            prompt += f"\n[a]lways adds allow rule: {safe_rule}"
        STATE.TUI.event_queue.put(("confirm", prompt, resp_event, holder))
        deadline = time.monotonic() + 300
        abort_evt = _tool_context().get("abort_evt")
        while not resp_event.wait(timeout=0.1):
            if (abort_evt is not None and abort_evt.is_set()) or time.monotonic() >= deadline:
                STATE.TUI.event_queue.put(("confirm_timeout", resp_event))
                return "no"
        return holder[0]
    suffix = " [y/N/a] " if safe_rule else " [y/N] "
    if safe_rule:
        print(f"('a' = always allow: {safe_rule})")
    try:
        answer = input(f"{prompt}{suffix}").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return "no"
    if answer in ("y", "yes"):
        return "yes"
    if answer in ("a", "always") and rule:
        return "always"
    return "no"


def note_denial(reason: str) -> str:
    """Track denials per agent run/session; escalate if the model keeps pushing."""
    runtime = _tool_context().get("runtime")
    sess = runtime.session if runtime is not None else None
    if runtime is not None:
        count = runtime.local_state.get("denials", 0) + 1
        runtime.local_state["denials"] = count
        if sess is not None and hasattr(sess, "denials"):
            sess.denials += 1
    else:
        STATE.DENIAL_COUNT += 1
        count = STATE.DENIAL_COUNT
    msg = f"ERROR: permission denied: {reason}"
    if count >= 5:
        msg += (f" ({count} denials this session — stop attempting this "
                "action and ask the user or choose a different approach)")
    return msg


# ---------------------------------------------------------------- project trust
# Project-level resources that execute code (mcp.json, hooks.json, plugins)
# load only for trusted projects. Structured entries record content hashes and
# optional expiry so modified resources or expired grants require re-trust.

def _load_trust_store() -> dict:
    if STATE.TRUST_FILE.is_file():
        try:
            data = json.loads(STATE.TRUST_FILE.read_text())
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {}


STATE.TRUST_STORE.clear()
STATE.TRUST_STORE.update(_load_trust_store())


def project_resource_hashes(cwd: Path) -> dict[str, str]:
    """Deterministic SHA-256 fingerprint of project code-executing resources."""
    hashes: dict[str, str] = {}
    base = Path(cwd)
    for cfg_dir in (".indiecode", ".my-harness"):
        for rel in ("mcp.json", "hooks.json", "config.json"):
            p = base / cfg_dir / rel
            if p.is_file():
                try:
                    hashes[f"{cfg_dir}/{rel}"] = hashlib.sha256(p.read_bytes()).hexdigest()
                except OSError:
                    pass
        pdir = base / cfg_dir / "plugins"
        if pdir.is_dir():
            for pf in sorted(pdir.glob("*.py")):
                if pf.is_file():
                    try:
                        hashes[f"{cfg_dir}/plugins/{pf.name}"] = hashlib.sha256(pf.read_bytes()).hexdigest()
                    except OSError:
                        pass
    return hashes


def _trust_entry_expired(entry: dict) -> bool:
    exp = entry.get("expires_at")
    if not exp:
        return False
    try:
        dt = datetime.fromisoformat(str(exp))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) >= dt
    except ValueError:
        return True


def is_trusted(cwd: Path) -> bool:
    if policy.active_profile(getattr(STATE, "POLICY_CWD", None) or cwd).block_extensions:
        return False
    runtime = _tool_context().get("runtime")
    if runtime is not None and runtime.session_trust:
        return True
    if STATE.SESSION_TRUST:
        return True
    entry = STATE.TRUST_STORE.get(str(cwd))
    if not entry:
        return False
    if isinstance(entry, bool):
        return entry
    if isinstance(entry, dict):
        if not entry.get("trusted"):
            return False
        if _trust_entry_expired(entry):
            _log(f"[project trust expired for {cwd}; re-run /trust to grant again]")
            return False
        recorded = entry.get("hashes")
        if isinstance(recorded, dict):
            current = project_resource_hashes(cwd)
            if current != recorded:
                _log(f"[project trust invalidated for {cwd}: code-executing resources changed; re-run /trust]")
                return False
        return True
    return False


def set_trusted(cwd: Path, trusted: bool, ttl_days: float | None = None):
    hashes = None
    if trusted:
        profile = policy.require_valid(getattr(STATE, "POLICY_CWD", None) or cwd)
        if profile.block_extensions:
            raise PermissionError(f"workspace profile {profile.name} blocks extensions")
        now = datetime.now(timezone.utc)
        expires = (now + timedelta(days=ttl_days)).isoformat() if ttl_days is not None else None
        hashes = project_resource_hashes(cwd)
        STATE.TRUST_STORE[str(cwd)] = {
            "trusted": True,
            "granted_at": now.isoformat(),
            "expires_at": expires,
            "hashes": hashes,
        }
    else:
        STATE.TRUST_STORE.pop(str(cwd), None)
    write_private_json(STATE.TRUST_FILE, STATE.TRUST_STORE)
    try:
        same_cwd = Path(cwd).resolve() == STATE.CWD.resolve()
    except OSError:
        same_cwd = Path(cwd) == STATE.CWD
    if same_cwd:
        STATE.SESSION_CONFIG_HASH = hashes.get(".indiecode/config.json") if trusted else None


def prune_trust_store() -> list[str]:
    """Remove trust entries for nonexistent directories, revoked, or expired grants."""
    removed = []
    for key in list(STATE.TRUST_STORE.keys()):
        entry = STATE.TRUST_STORE[key]
        missing = not Path(key).exists()
        revoked = (entry is False) or (isinstance(entry, dict) and not entry.get("trusted"))
        expired = isinstance(entry, dict) and _trust_entry_expired(entry)
        if missing or revoked or expired:
            STATE.TRUST_STORE.pop(key, None)
            removed.append(key)
    if removed:
        write_private_json(STATE.TRUST_FILE, STATE.TRUST_STORE)
    return removed


def project_resources_present() -> bool:
    cwd = STATE.CWD
    return ((cwd / ".indiecode" / "mcp.json").is_file()
            or (cwd / ".indiecode" / "config.json").is_file()
            or (cwd / ".indiecode" / "plugins").is_dir()
            or (cwd / ".indiecode" / "hooks.json").is_file()
            or (cwd / ".my-harness" / "mcp.json").is_file()
            or (cwd / ".my-harness" / "plugins").is_dir()
            or (cwd / ".my-harness" / "hooks.json").is_file())
