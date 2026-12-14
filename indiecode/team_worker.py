"""Single team task subprocess. Startup data arrives on stdin."""
import json
import os
import signal
import sys
import threading

from pathlib import Path

from . import core, operations, permissions, policy, providers
from .execution_context import _TOOL_CONTEXT
from .state import STATE, _emit

_FILES = {"edit", "ls", "read", "search", "write"}
_DISABLED = {"jobs", "memory", "revert", "task"}


def _install_policy(workspace, source):
    workspace = Path(workspace).resolve()
    source = Path(source).resolve()
    check_permission = permissions.check_permission
    check_dangerous_path = permissions.check_dangerous_path

    def _deny(name, reason, profile=None):
        profile = policy.active_profile(source) if profile is None else profile
        try:
            policy.audit("permission", profile=profile, tool=name, decision="deny")
        except (OSError, ValueError, RuntimeError) as exc:
            return "deny", f"operator audit is unavailable: {exc}"
        return "deny", reason

    def danger(path):
        try:
            target = (workspace / path).resolve()
            relative = target.relative_to(workspace)
        except (OSError, RuntimeError, ValueError):
            return check_dangerous_path(path)
        # Worktrees live under the team's private state directory. Apply the
        # usual path guards to their original location and control surfaces.
        for protected in (*permissions.PROTECTED_PROJECT_DIRS, *permissions.PROTECTED_PROJECT_FILES):
            if relative.is_relative_to(protected):
                return f"path is a protected project control surface ({protected})"
        return check_dangerous_path(str(source / relative))

    def check(name, args):
        if name in _DISABLED or (name == "bash" and args.get("background")):
            return _deny(name, "team workers use bounded, foreground tasks")
        if name not in _FILES:
            return check_permission(name, args)
        try:
            target = Path(str(args.get("path") or "."))
            resolved = (workspace / target).resolve()
            relative = resolved.relative_to(workspace)
        except (OSError, RuntimeError, ValueError):
            return _deny(name, "path is outside the team worktree")
        if ".git" in relative.parts:
            return _deny(name, "path is Git metadata")
        profile = policy.active_profile(source)
        if profile.error:
            return _deny(name, profile.error, profile=profile)
        original = {**args, "path": str(source / relative)}
        for rule in (*STATE.PERMISSIONS.get("deny", []), *profile.deny):
            if permissions._rule_matches(rule, name, original):
                return _deny(name, f"matches deny rule '{rule}'", profile=profile)
        return check_permission(name, args)

    permissions.check_permission = check
    permissions.check_dangerous_path = danger
    build = core.build_capabilities

    def build_capabilities(*args, **kwargs):
        capabilities = build(*args, **kwargs)
        for name in _DISABLED:
            capabilities.tools.pop(name, None)
        capabilities.schemas[:] = [schema for schema in capabilities.schemas
                                    if schema["function"]["name"] not in _DISABLED]
        return capabilities

    core.build_capabilities = build_capabilities


def _verify(request):
    STATE.JSON_MODE = True
    if STATE.CONFIG_ERRORS:
        core._failure(", ".join(STATE.CONFIG_ERRORS), 2, "configuration")
    if permissions.configuration_error():
        core._failure(permissions.configuration_error(), 2, "configuration")
    providers.load_providers(strict=True)
    abort = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: abort.set())
    signal.signal(signal.SIGTERM, lambda *_: abort.set())
    token = _TOOL_CONTEXT.set({"abort_evt": abort})
    try:
        if not operations.verify(request["command"], request["timeout"]):
            core._failure("verification failed", 4, "verification_failed")
        _emit({"type": "done", "result": "Verification command passed."})
    except PermissionError as exc:
        core._failure(exc, 3, "denied")
    except KeyboardInterrupt:
        _emit({"type": "aborted"})
        raise SystemExit(130) from None
    finally:
        _TOOL_CONTEXT.reset(token)


def main():
    request = json.load(sys.stdin)
    operations.set_cwd(Path.cwd())
    configured_mode = STATE.PERMISSIONS.get("mode", STATE.MODE)
    if STATE.MODE in ("plan", "edit", "yolo"):
        STATE.MODE = min(STATE.MODE, configured_mode, key=("plan", "edit", "yolo").index)
        STATE.PERMISSIONS["mode"] = STATE.MODE
    STATE.SESSION_DIR = Path(request["state"]) / "sessions"
    STATE.SPOOL_DIR = Path(request["state"]) / "spool"
    STATE.CHECKPOINTS_ENABLED = False
    STATE.BASH_INHERIT_API_KEYS = False
    STATE.POLICY_CWD = Path(request["source"]).resolve()
    if policy.active_profile(STATE.POLICY_CWD).read_only:
        STATE.MODE = STATE.PERMISSIONS["mode"] = "plan"
    if request.get("tools") is not None:
        _DISABLED.update(set(core.STATE.TOOLS) - set(request["tools"]))
        _DISABLED.update({"repo", "skill", "todo", "session_info", "codemode"} - set(request["tools"]))
    _install_policy(STATE.CWD, Path(request["source"]))
    if request["role"] == "implement" and STATE.MODE == "plan":
        STATE.JSON_MODE = True
        core._failure("implementation requires edit mode", 3, "denied")
    if request.get("command") is not None:
        _verify(request)
        return
    # The prompt contains handoff data. Disable @file expansion and keep the
    # prompt out of the shell environment and process arguments.
    core.make_user_message = lambda text: text
    os.environ["INDIECODE_WORKER_PROMPT"] = request["prompt"]
    os.environ.pop("INDIECODE_WORKER_SESSION", None)
    argv = ["--worker", "--no-extensions", "--no-checkpoint", "--max-rounds",
            str(request["max_rounds"])]
    for option in ("provider", "model", "base-url", "effort", "codemode", "max-tokens", "max-cost-usd"):
        if request["settings"].get(option):
            argv.extend([f"--{option}", request["settings"][option]])
    core.main(argv)
