"""Operator-only change plans. Never exposed as an agent tool."""
import argparse
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import uuid

from . import operations, permissions, policy, providers
from .state import STATE, _emit, sanitize_display_text
from .tools.common import ToolResult, ensure_private_directory, write_private_json, write_private_text
from .tools.file_ops import _file_version, _open_regular, _replace_file, _validate_file, tool_bash


def _step(command, timeout):
    try:
        result = tool_bash(command, timeout=timeout)
        if not isinstance(result, ToolResult):
            result = ToolResult.from_text(result, tool="bash")
        return result
    except KeyboardInterrupt:
        return ToolResult.failure("interrupted", interrupted=True)
    except Exception as exc:
        return ToolResult.failure(str(exc))


def _shell_change(argv):
    parser = argparse.ArgumentParser(prog="ic change", description=(
        "Preview a shell change with a required check and compensating command. "
        "Execution requires a terminal and approval of all three commands. "
        "See also 'ic change file --help' and 'ic change restore --help'."))
    parser.add_argument("--cwd")
    parser.add_argument("--timeout", default=300, type=operations.positive_int,
                        help="timeout per step in seconds")
    for step in ("apply", "check", "rollback"):
        parser.add_argument("--" + step, required=True, metavar="COMMAND")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true", help="request approval and execute")
    mode.add_argument("--json", action="store_true", help="print the preview as JSON")
    args = parser.parse_args(argv)
    STATE.JSON_MODE = args.json
    if args.cwd:
        operations.set_cwd(args.cwd)
    if STATE.CONFIG_ERRORS:
        raise ValueError(", ".join(STATE.CONFIG_ERRORS))
    providers.load_providers(strict=True)
    steps = {name: getattr(args, name) for name in ("apply", "check", "rollback")}
    if any(not cmd.strip() or "\x00" in cmd for cmd in steps.values()):
        parser.error("all three commands must be non-empty")
    plan = dict(cwd=str(STATE.CWD), timeout=args.timeout, steps=steps,
                uid=os.geteuid() if hasattr(os, "geteuid") else None)
    digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    decisions = {name: permissions.check_permission("bash", {"command": cmd})
                 for name, cmd in steps.items()}
    if args.json:
        safe_plan = {**plan, "steps": {k: policy.filter_output(v) for k, v in steps.items()}}
        safe_decisions = {k: (d, policy.filter_output(r)) for k, (d, r) in decisions.items()}
        _emit(dict(type="change_plan", **safe_plan, policy=safe_decisions, sha256=digest))
        return
    print("Planned change (commands run in separate shells)", file=sys.stderr)
    print(sanitize_display_text(policy.filter_output(json.dumps(plan, indent=2))), file=sys.stderr)
    for name, (decision, reason) in decisions.items():
        if decision != "allow":
            print(f"{name}  {decision}  {sanitize_display_text(policy.filter_output(reason))}", file=sys.stderr)
    if not args.execute:
        print("Preview only. Use --execute to request approval.", file=sys.stderr)
        return
    if any(decision == "deny" for decision, _ in decisions.values()):
        raise PermissionError("change denied by shell policy")
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise PermissionError("interactive approval requires a terminal")
    phrase = "apply " + digest[:12]
    print("A failed or interrupted apply or check will run the rollback command.\n"
          f"Type {phrase} to approve all three steps: ", end="", flush=True, file=sys.stderr)
    if sys.stdin.readline().strip() != phrase:
        raise PermissionError("change was not approved")

    directory = _settings_root()
    ensure_private_directory(directory)
    if os.name == "posix":
        directory = _private_directory(directory)
    path = directory / (uuid.uuid4().hex + ".json")
    receipt = dict(sha256=digest, cwd=plan["cwd"], uid=plan["uid"], started=time.time(),
                   timeout=args.timeout, status="running", steps=[])
    _receipt_write(path, receipt)
    print(sanitize_display_text(policy.filter_output(f"Receipt {path}")), file=sys.stderr)
    code = 0
    for name, command in steps.items():
        if name == "rollback" and not code:
            break
        if name == "check" and code:
            continue
        result = _step(command, args.timeout)
        receipt["steps"].append(dict(name=name, ok=result.ok,
                                     exit_code=result.metadata.get("exit_code")))
        if name == "rollback":
            receipt["status"] = "rolled_back" if result.ok else "rollback_failed"
            if not result.ok:
                code = 5
        elif not result.ok:
            code = 130 if result.metadata.get("interrupted") else 4
        elif name == "check":
            receipt["status"] = "verified"
        # Diagnostic output must never prevent a compensating command.
        try:
            print(name, sanitize_display_text(policy.filter_output(result.text)), file=sys.stderr, flush=True)
        except OSError:
            pass
    receipt["finished"] = time.time()
    try:
        _receipt_write(path, receipt)
    except OSError as exc:
        try:
            print(sanitize_display_text(policy.filter_output(f"receipt update failed: {exc}")),
                  file=sys.stderr)
        except OSError:
            pass
    try:
        policy.audit("change_executed", tool="bash", status=receipt["status"])
    except (OSError, ValueError, RuntimeError):
        pass
    return code


_FILE_LIMIT = 256 * 1024
_SYSTEM_ROOTS = (*permissions.SYSTEM_PATH_PREFIXES, "/lib", "/lib64", "/run", "/var")
_RECEIPT_ID = re.compile(r"[a-f0-9]{32}")


def _read_text(path, *, private=False, limit=_FILE_LIMIT):
    stream, info = _open_regular(path)
    with stream:
        if private and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise PermissionError(f"expected a private file owned by the current user: {path}")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path} exceeds the {limit} byte limit")
    if b"\x00" in data:
        raise ValueError(f"{path} contains binary data")
    _validate_file(path, path, info)
    return data.decode("utf-8"), info


def _describe_file(text, info):
    content = text.encode("utf-8")
    return {"sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content),
            "mode": stat.S_IMODE(info.st_mode), "uid": info.st_uid, "gid": info.st_gid}


def _snapshot(target):
    text, info = _read_text(target)
    if info.st_nlink != 1 or info.st_mode & (stat.S_ISUID | stat.S_ISGID):
        raise PermissionError("file changes require a regular file with one link and no set-ID bits")
    return text, info


def _settings_root():
    return (STATE.HARNESS_HOME / "changes").absolute()


def _private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError(f"expected a private directory owned by the current user: {path}")
    return path.resolve(strict=True)


def _workspace_file(path, system=False):
    root = STATE.CWD.resolve(strict=True)
    target = path.expanduser()
    if not target.is_absolute():
        target = root / target
    resolved = target.resolve(strict=True)
    if system:
        if target != resolved or not resolved.is_relative_to("/etc") or resolved.is_relative_to(STATE.HARNESS_HOME.resolve()):
            raise PermissionError("system changes require an existing path under /etc without symlinks")
        return target
    if (target != resolved or root == Path("/") or not resolved.is_relative_to(root)
            or any(resolved.is_relative_to(Path(system)) for system in _SYSTEM_ROOTS)
            or resolved.is_relative_to(STATE.HARNESS_HOME.resolve())):
        raise PermissionError("select an existing file in the workspace using a path without symlinks")
    return target


def _diff(before, after):
    before_lines = before.splitlines(keepends=True)
    after_lines = after.splitlines(keepends=True)
    if len(before_lines) + len(after_lines) > 20_000:
        return "", True
    diff = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                   for line in difflib.unified_diff(before_lines, after_lines,
                                                   fromfile="before", tofile="after"))
    limit = 64 * 1024
    encoded = diff.encode("utf-8")
    return encoded[:limit].decode("utf-8", "ignore"), len(encoded) > limit


def _approval(action, digest):
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise PermissionError("interactive approval requires a terminal")
    phrase = action + " " + digest[:12]
    print(f"Type {phrase} to approve this file change: ", end="", flush=True,
          file=sys.stderr)
    if sys.stdin.readline().strip() != phrase:
        raise PermissionError("file change was not approved")


def _restore_input(reference):
    directory = _private_directory(_settings_root())
    supplied = Path(reference).expanduser()
    if _RECEIPT_ID.fullmatch(reference):
        supplied = directory / (reference + ".json")
    receipt = supplied.absolute()
    if (receipt.parent.resolve(strict=True) != directory or receipt.suffix != ".json"
            or not _RECEIPT_ID.fullmatch(receipt.stem)):
        raise PermissionError(f"select a file change receipt in {directory}")
    receipt = directory / receipt.name
    raw, _ = _read_text(receipt, private=True)
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("type") != "file_change_receipt":
        raise ValueError("expected a transactional file change receipt")
    if data.get("status") not in ("running", "verified", "rollback_failed"):
        raise ValueError("receipt has no change to restore")
    plan = data.get("plan")
    if (not isinstance(plan, dict) or not isinstance(plan.get("cwd"), str)
            or not isinstance(plan.get("path"), str) or not isinstance(plan.get("before"), dict)
            or not isinstance(plan.get("after"), dict)
            or _plan_digest(plan) != data.get("sha256")):
        raise ValueError("invalid file change receipt")
    backup = receipt.with_suffix(".before")
    contents, _ = _read_text(backup, private=True)
    if hashlib.sha256(contents.encode("utf-8")).hexdigest() != plan.get("before", {}).get("sha256"):
        raise ValueError("file change backup failed integrity verification")
    return receipt, plan, contents


def _plan_digest(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()


def _receipt_write(path, receipt):
    write_private_json(path, receipt)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _verify_file(target, expected):
    text, info = _snapshot(target)
    if _describe_file(text, info) != expected:
        raise OSError("file verification failed: content or metadata changed")
    return info


def _rollback_file(target, before, plan, parent_fd):
    current, current_info = _snapshot(target)
    description = _describe_file(current, current_info)
    if description == plan["before"]:
        return
    if description != plan["after"]:
        raise OSError("file changed since the transaction; preserve the current file and use the receipt")
    _replace_file(target, target, current_info, before.encode("utf-8"))
    os.fsync(parent_fd)
    _verify_file(target, plan["before"])


def _check_step(plan, receipt, name):
    command = (plan.get("steps") or {}).get(name)
    if not command:
        return
    result = _step(command, plan["timeout"])
    receipt.setdefault("checks", []).append({"step": name, "ok": result.ok,
                                              "exit_code": result.metadata.get("exit_code")})
    if result.metadata.get("interrupted"):
        raise KeyboardInterrupt
    if not result.ok:
        raise OSError(f"{name} failed: " + sanitize_display_text(policy.filter_output(result.text[-1000:])))


def _apply_file(target, plan, before, after, preview_info):
    import fcntl

    parent_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(parent_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OSError("another file change is running in this directory") from exc
        current = _verify_file(target, plan["before"])
        if _file_version(current) != _file_version(preview_info):
            raise OSError("file changed after the preview; review the change again")
        directory = _settings_root()
        ensure_private_directory(directory)
        directory = _private_directory(directory)
        path = directory / (uuid.uuid4().hex + ".json")
        receipt = {"type": "file_change_receipt", "sha256": _plan_digest(plan), "plan": plan,
                   "backup": path.with_suffix(".before").name,
                   "started": time.time(), "status": "running"}
        write_private_text(path.with_suffix(".before"), before)
        _receipt_write(path, receipt)
        print(sanitize_display_text(policy.filter_output(f"Receipt {path}")), file=sys.stderr, flush=True)
        replaced = False
        try:
            if before != after:
                _replace_file(target, target, current, after.encode("utf-8"))
                replaced = True
            os.fsync(parent_fd)
            _verify_file(target, plan["after"])
            for step in ("validate", "reload", "check"):
                if step in (plan.get("steps") or {}):
                    receipt["phase"] = step
                    _receipt_write(path, receipt)
                    _check_step(plan, receipt, step)
            _verify_file(target, plan["after"])
        except (OSError, ValueError, KeyboardInterrupt) as exc:
            receipt["error"] = policy.filter_output(str(exc)) or "interrupted"
            code = 130 if isinstance(exc, KeyboardInterrupt) else 4
            reloaded = receipt.get("phase") == "reload" or any(
                c["step"] == "reload" for c in receipt.get("checks", ())
            )
            if not replaced and not reloaded:
                receipt["status"] = "failed"
            else:
                try:
                    if replaced:
                        _rollback_file(target, before, plan, parent_fd)
                    if reloaded:
                        _check_step(plan, receipt, "reload")
                        _check_step(plan, receipt, "check")
                    receipt["status"] = "rolled_back"
                except (OSError, ValueError, KeyboardInterrupt) as rollback:
                    receipt["status"] = "rollback_failed"
                    receipt["rollback_error"] = policy.filter_output(str(rollback)) or "interrupted"
                    code = 5
        else:
            receipt["status"] = "verified"
            code = 0
        receipt["finished"] = time.time()
        receipt_error = None
        try:
            _receipt_write(path, receipt)
        except OSError as exc:
            receipt_error = policy.filter_output(str(exc))
        try:
            policy.audit("change_executed", tool="write", status=receipt["status"])
        except (OSError, ValueError, RuntimeError):
            pass
        print(receipt["status"], file=sys.stderr)
        if receipt.get("error"):
            print(sanitize_display_text(policy.filter_output(receipt["error"])), file=sys.stderr)
        if receipt.get("rollback_error"):
            print(sanitize_display_text(policy.filter_output(receipt["rollback_error"])), file=sys.stderr)
        if receipt_error:
            print(sanitize_display_text(policy.filter_output(f"receipt update failed: {receipt_error}")),
                  file=sys.stderr)
        return code
    finally:
        os.close(parent_fd)


def _file_change(mode, argv):
    parser = argparse.ArgumentParser(prog=f"ic change {mode}")
    parser.add_argument("--cwd", type=Path)
    if mode == "restore":
        parser.add_argument("receipt", help="receipt path or ID")
    else:
        parser.add_argument("file", type=Path, metavar="PATH")
        parser.add_argument("--from", dest="source", type=Path, required=True,
                            help="UTF-8 file containing the proposed replacement")
    parser.add_argument("--system", action="store_true", help="explicitly target an existing file under /etc")
    parser.add_argument("--timeout", type=operations.positive_int)
    for step in ("validate", "reload", "check"):
        parser.add_argument("--" + step, metavar="COMMAND")
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--execute", action="store_true", help="approve and execute in a terminal")
    options.add_argument("--json", action="store_true", help="print the preview as JSON")
    args = parser.parse_args(argv)
    STATE.JSON_MODE = args.json
    if os.name != "posix":
        raise OSError("transactional file changes require a POSIX host")
    if STATE.CONFIG_ERRORS:
        raise ValueError(", ".join(STATE.CONFIG_ERRORS))
    if mode == "restore":
        receipt, original, after = _restore_input(args.receipt)
        orig_steps = original.get("steps") or {}
        if not isinstance(orig_steps, dict):
            raise ValueError("invalid file change receipt")
        for key in ("validate", "reload", "check"):
            if getattr(args, key) is None:
                setattr(args, key, orig_steps.get(key))
        if args.timeout is None:
            args.timeout = original.get("timeout")
        operations.set_cwd(args.cwd or original["cwd"])
        if str(STATE.CWD) != original["cwd"]:
            raise PermissionError("receipt belongs to a different workspace")
        target = _workspace_file(Path(original["path"]), args.system)
        read_decision, read_reason = permissions.check_permission("read", {"path": str(target)})
        if read_decision == "deny":
            raise PermissionError(read_reason)
    else:
        if args.cwd:
            operations.set_cwd(args.cwd)
        target = _workspace_file(args.file, args.system)
        read_decision, read_reason = permissions.check_permission("read", {"path": str(target)})
        if read_decision == "deny":
            raise PermissionError(read_reason)
        source = args.source.expanduser()
        if not source.is_absolute():
            source = STATE.CWD / source
        source = source.resolve(strict=True)
        source_decision, source_reason = permissions.check_permission("read", {"path": str(source)})
        if source_decision == "deny":
            raise PermissionError(source_reason)
        after, _ = _read_text(source)
    before, before_info = _snapshot(target)
    plan = {"cwd": str(STATE.CWD), "path": str(target), "before": _describe_file(before, before_info),
            "after": _describe_file(after, before_info)}
    steps = {step: getattr(args, step) for step in ("validate", "reload", "check")
             if getattr(args, step) is not None}
    if any(not isinstance(command, str) or not command.strip() or "\x00" in command
           for command in steps.values()):
        parser.error("change commands must be non-empty without NUL bytes")
    if (args.system or args.reload) and not (args.validate and args.check):
        parser.error("system or reload changes require both --validate and --check")
    if steps:
        providers.load_providers(strict=True)
        plan.update(steps=steps, timeout=operations.positive_int(args.timeout or 60))
    if args.system:
        plan.update(system=True, uid=os.geteuid())
    action = "apply"
    if mode == "restore":
        if plan["before"] == original["before"]:
            # The original contents and metadata are already in place.
            after = before
            plan["after"] = plan["before"]
        elif plan["before"] != original["after"]:
            raise OSError("file changed since the receipt was created; review its current contents")
        plan["restores"] = receipt.stem
        action = "restore"
    decision, reason = permissions.check_permission("write", {"path": str(target)})
    for command in steps.values():
        outcome, detail = permissions.check_permission("bash", {"command": command})
        if outcome == "deny" or (outcome == "ask" and decision == "allow"):
            decision, reason = outcome, detail
    digest = _plan_digest(plan)
    if decision == "deny":
        difference, truncated = "", False
    else:
        difference, truncated = _diff(before, after)
        difference = policy.filter_output(difference)
    preview_plan = ({**plan, "steps": {k: policy.filter_output(v) for k, v in steps.items()}}
                    if steps else plan)
    preview = {"type": "file_change_plan", **preview_plan, "sha256": digest, "diff": difference,
               "diff_truncated": truncated,
               "policy": {"decision": decision, "reason": policy.filter_output(reason)},
               "changed": before != after}
    if args.json:
        _emit(preview)
        return 0
    print(sanitize_display_text(policy.filter_output(f"File change {target}")), file=sys.stderr)
    for key, value in (("Before", plan["before"]), ("After", plan["after"])):
        print(f"{key:6} {value['bytes']} bytes  SHA-256 {value['sha256']}", file=sys.stderr)
    if difference:
        print(sanitize_display_text(policy.filter_output(difference)), end="", file=sys.stderr)
    if truncated:
        print("Diff exceeds the preview limit.", file=sys.stderr)
    if steps:
        print("Approved commands may run on apply and rollback.", file=sys.stderr)
        print(sanitize_display_text(policy.filter_output(json.dumps(steps, indent=2))), file=sys.stderr)
    if decision != "allow":
        print(f"{decision}  {sanitize_display_text(policy.filter_output(reason))}", file=sys.stderr)
    if not args.execute:
        return 0
    if failure := permissions.configuration_error():
        raise PermissionError(failure)
    if decision == "deny":
        raise PermissionError(reason)
    if before == after and not (mode == "restore" and steps):
        return 0
    _approval(action, digest)
    return _apply_file(target, plan, before, after, before_info)


def change_cli(argv):
    if argv and argv[0] in ("file", "restore"):
        return _file_change(argv[0], argv[1:])
    return _shell_change(argv)
