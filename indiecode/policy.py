"""Operator-managed workspace restrictions and local audit records."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time

from .state import STATE, _emit, _redact, sanitize_display_text
from .tools.common import ensure_private_directory, write_private_json
from .tools.file_ops import _open_regular

_IDENTIFIER = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,79}")
_ENV_NAME = re.compile(r"[a-zA-Z_][a-zA-Z_0-9]{0,127}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_GRANT_TOOLS = frozenset(("bash", "write", "edit"))
_LIMIT = 256 * 1024
_EVENT_LIMIT = 4096
_GENESIS = "0" * 64
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_AUTH_HEADER = re.compile(r"(?im)\b(authorization\s*:\s*(?:basic|bearer)\s+)[^\s,;]+")
_SECRET_ASSIGNMENT = re.compile(
    r'''(?ix)(\b(?:[a-z0-9]+_)*(?:api[_-]?key|access[_-]?token|session[_-]?token|
               client[_-]?secret|password|passwd|secret[_-]?key|secret[_-]?access[_-]?key|
               private[_-]?key|authorization|token)\b["']?\s*(?:=|:)\s*)
              (\[redacted\]|"(?:\\[^\r\n]|[^"\\\r\n])*"|'(?:\\[^\r\n]|[^'\\\r\n])*'|[^\s,;}\]]+)'''
)


class PolicyError(PermissionError):
    """A user-owned policy failed validation or denied an operation."""


@dataclass(frozen=True)
class Grant:
    tool: str
    target: str
    expires_at: datetime

    def current(self):
        return datetime.now(timezone.utc) < self.expires_at


@dataclass(frozen=True)
class Profile:
    name: str
    workspace: Path
    environment: str
    read_only: bool = False
    require_grants: bool = False
    block_extensions: bool = False
    audit_enabled: bool = False
    deny: tuple[str, ...] = ()
    grants: tuple[Grant, ...] = ()
    redact_env: tuple[str, ...] = ()
    extension_digests: dict[str, dict] | None = field(default=None, repr=False)
    require_signed_extensions: bool = False
    error: str | None = None


def _state_file(name):
    return STATE.HARNESS_HOME.expanduser().absolute() / name


def _read_private(path, *, limit=_LIMIT):
    stream, info = _open_regular(path)
    with stream:
        owned = not hasattr(os, "geteuid") or info.st_uid == os.geteuid()
        if not owned or info.st_mode & 0o077:
            raise PolicyError(f"expected a private operator file owned by the current user: {path}")
        directory = path.parent.stat()
        owned = not hasattr(os, "geteuid") or directory.st_uid == os.geteuid()
        if not owned or directory.st_mode & 0o022:
            raise PolicyError(f"operator state directory is writable by other users: {path.parent}")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise PolicyError(f"operator file exceeds {limit} bytes: {path}")
    return data


def _document():
    path = _state_file("policy.json")
    try:
        raw = _read_private(path)
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise PolicyError(f"invalid JSON in {path}") from exc
    if not isinstance(data, dict):
        raise PolicyError(f"expected an object in {path}")
    if set(data) - {"version", "audit", "profiles"}:
        raise PolicyError("unknown top-level policy setting")
    if type(data.get("version", 1)) is not int or data.get("version", 1) != 1:
        raise PolicyError("unsupported policy version")
    return data


def _bool(data, key, default=False):
    value = data.get(key, default)
    if type(value) is not bool:
        raise PolicyError(f"'{key}' must be true or false")
    return value


def _strings(data, key, *, pattern=None):
    rows = data.get(key, [])
    if not isinstance(rows, list) or not all(
        isinstance(item, str) and bool(item.strip()) and len(item) <= 1024
        and (pattern is None or pattern.fullmatch(item))
        for item in rows
    ):
        raise PolicyError(f"'{key}' must be a list of valid strings")
    return tuple(rows)


def _expiry(value):
    if not isinstance(value, str):
        raise PolicyError("grant expiry must be an ISO 8601 date and time with a timezone")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError as exc:
        raise PolicyError("invalid grant expiry") from exc
    if parsed.utcoffset() is None:
        raise PolicyError("grant expiry must specify a timezone")
    return parsed


def _grant_target(tool, target, workspace):
    if tool not in _GRANT_TOOLS or not isinstance(target, str) or not target.strip() or "\x00" in target:
        raise PolicyError("a grant requires a bash, write, or edit tool and an exact target")
    if tool == "bash":
        return target.strip()
    path = (workspace / Path(target).expanduser()).resolve()
    if not path.is_relative_to(workspace):
        raise PolicyError("file grant target must be within the profile workspace")
    return str(path)


def _grants(value, workspace):
    if not isinstance(value, list):
        raise PolicyError("'grants' must be a list")
    grants = []
    for grant in value:
        if not isinstance(grant, dict) or set(grant) != {"tool", "target", "expires_at"}:
            raise PolicyError("each grant requires tool, target and expires_at")
        tool = grant["tool"]
        if not isinstance(tool, str):
            raise PolicyError("grant tool must be a string")
        grants.append(Grant(tool, _grant_target(tool, grant["target"], workspace),
                            _expiry(grant["expires_at"])))
    return tuple(grants)


def _pins(value, workspace):
    if not isinstance(value, dict):
        raise PolicyError("'extension_digests' must be an object keyed by path")
    pins = {}
    for path, pin in value.items():
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            raise PolicyError("invalid extension path")
        path = str((workspace / Path(path).expanduser()).resolve())
        if isinstance(pin, str):
            pin = {"sha256": pin}
        if (not isinstance(pin, dict) or set(pin) - {"sha256", "hmac_sha256"}
                or "sha256" not in pin or not all(isinstance(value, str) and _SHA256.fullmatch(value)
                                                   for value in pin.values())):
            raise PolicyError("invalid extension SHA-256 digest or HMAC")
        if path in pins:
            raise PolicyError("duplicate extension path")
        pins[path] = pin
    return pins


def _profiles(document):
    profiles = document.get("profiles", {})
    if not isinstance(profiles, dict):
        raise PolicyError("'profiles' must be an object")
    seen = set()
    for name, data in profiles.items():
        supported = {"workspace", "environment", "read_only", "require_grants", "block_extensions",
                     "audit", "deny", "grants", "redact_env", "extension_digests",
                     "require_signed_extensions"}
        if not _IDENTIFIER.fullmatch(name) or not isinstance(data, dict) or set(data) - supported:
            raise PolicyError(f"invalid workspace profile: {name}")
        root = data.get("workspace")
        if not isinstance(root, str) or not Path(root).expanduser().is_absolute():
            raise PolicyError(f"profile {name} requires an absolute workspace path")
        workspace = Path(root).expanduser().resolve()
        environment = data.get("environment", "")
        if not isinstance(environment, str) or (environment and not _IDENTIFIER.fullmatch(environment)):
            raise PolicyError(f"invalid environment for profile {name}")
        key = (workspace, environment.lower())
        if key in seen:
            raise PolicyError("multiple policy profiles describe the same workspace and environment")
        seen.add(key)
        read_only = _bool(data, "read_only")
        signed = _bool(data, "require_signed_extensions")
        digests = _pins(data.get("extension_digests", {}), workspace) if (
            signed or "extension_digests" in data
        ) else None
        yield Profile(name, workspace, environment.lower(), read_only=read_only,
                      require_grants=_bool(data, "require_grants"),
                      block_extensions=_bool(data, "block_extensions") or read_only,
                      audit_enabled=_bool(data, "audit", _bool(document, "audit")),
                      deny=_strings(data, "deny"), grants=_grants(data.get("grants", []), workspace),
                      redact_env=_strings(data, "redact_env", pattern=_ENV_NAME),
                      extension_digests=digests, require_signed_extensions=signed)


def _select(document, workspace, environment):
    profiles = [profile for profile in _profiles(document) if workspace.is_relative_to(profile.workspace)
                and profile.environment in ("", environment)]
    production = environment in ("prod", "production")
    if not profiles:
        return Profile("production" if production else "default", workspace, environment,
                       read_only=production, block_extensions=production,
                       audit_enabled=_bool(document, "audit"))
    ordered = sorted(profiles, key=lambda item: (len(item.workspace.parts), bool(item.environment)))
    selected = ordered[-1]
    read_only = production or any(profile.read_only for profile in ordered)
    digests = None
    for profile in ordered:
        if profile.extension_digests is not None:
            digests = {} if digests is None else digests
            digests.update(profile.extension_digests)
    return replace(
        selected,
        environment=environment,
        read_only=read_only,
        require_grants=any(profile.require_grants for profile in ordered),
        block_extensions=production or read_only or any(profile.block_extensions for profile in ordered),
        audit_enabled=any(profile.audit_enabled for profile in ordered),
        deny=tuple(dict.fromkeys(rule for profile in ordered for rule in profile.deny)),
        redact_env=tuple(dict.fromkeys(var for profile in ordered for var in profile.redact_env)),
        extension_digests=digests,
        require_signed_extensions=any(profile.require_signed_extensions for profile in ordered),
    )


def active_profile(cwd=None):
    workspace = Path(cwd if cwd is not None else (getattr(STATE, "POLICY_CWD", None) or STATE.CWD))
    environment = os.environ.get("INDIECODE_ENVIRONMENT", "development").strip().lower()
    try:
        workspace = workspace.resolve()
        if not _IDENTIFIER.fullmatch(environment):
            raise PolicyError("INDIECODE_ENVIRONMENT must name an environment")
        return _select(_document(), workspace, environment)
    except (OSError, ValueError, RuntimeError) as exc:
        return Profile("invalid", workspace, environment, read_only=True, block_extensions=True,
                       error=str(exc))


def require_valid(cwd=None):
    profile = active_profile(cwd)
    if profile.error:
        raise PolicyError(profile.error)
    return profile


def matching_grant(profile, name, args, cwd=None):
    if name not in _GRANT_TOOLS or not profile.grants:
        return None
    workspace = Path(cwd if cwd is not None else STATE.CWD).resolve()
    if not workspace.is_relative_to(profile.workspace):
        return None
    if name == "bash":
        target = args.get("command", "")
    else:
        raw = args.get("path")
        if not isinstance(raw, str) or not raw:
            return None
        target = str(workspace / raw)
    try:
        target = _grant_target(name, target, profile.workspace)
    except (OSError, ValueError, RuntimeError):
        return None
    return next((grant for grant in profile.grants if grant.tool == name and grant.target == target
                 and grant.current()), None)


def _secret_values(profile):
    names = {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "GITHUB_TOKEN",
             "GH_TOKEN", "GITLAB_TOKEN", "GLAB_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
             *profile.redact_env}
    values = {os.environ[name] for name in names if len(os.environ.get(name, "")) >= 3}
    return sorted(values, key=len, reverse=True)


def filter_output(text, cwd=None):
    """Mask common credential forms and configured environment values."""
    text = _redact(text)
    text = _PRIVATE_KEY.sub("[redacted private key]", text)
    text = _AUTH_HEADER.sub(r"\1[redacted]", text)
    def mask_assignment(match):
        assignment, value = match.groups()
        quote = value[0] if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'" else ""
        return f"{assignment}{quote}[redacted]{quote}"

    text = _SECRET_ASSIGNMENT.sub(mask_assignment, text)
    for value in _secret_values(active_profile(cwd)):
        text = text.replace(value, "[redacted]")
    return text


def _signing_key():
    raw = _read_private(_state_file("extension-signing.key"), limit=1024)
    if len(raw) != 32:
        raise PolicyError("extension signing key must contain 32 bytes")
    return raw


def _signature(profile, path, digest):
    data = "\x00".join(("indiecode-extension-v1", profile.name, str(profile.workspace),
                         str(path), digest)).encode("utf-8")
    return hmac.new(_signing_key(), data, hashlib.sha256).hexdigest()


def verify_extension(path, raw=None, cwd=None):
    profile = require_valid(cwd)
    if profile.block_extensions:
        raise PolicyError(f"extensions are blocked by workspace profile {profile.name}")
    if profile.extension_digests is None:
        return
    path = Path(path).absolute()
    if path.resolve() != path:
        raise PolicyError("extension paths must resolve without aliases or symlinks")
    pin = profile.extension_digests.get(str(path))
    if pin is None:
        raise PolicyError(f"extension is missing an approved digest: {path}")
    if raw is None:
        raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if not hmac.compare_digest(pin["sha256"], digest):
        raise PolicyError(f"extension digest mismatch: {path}")
    signed = pin.get("hmac_sha256")
    if profile.require_signed_extensions and signed is None:
        raise PolicyError(f"extension requires an HMAC signature: {path}")
    if signed is not None and not hmac.compare_digest(signed, _signature(profile, path, digest)):
        raise PolicyError(f"extension signature mismatch: {path}")


def _new_key(path):
    ensure_private_directory(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(secrets.token_bytes(32))
        stream.flush()
        os.fsync(stream.fileno())


@contextmanager
def _locked(state_name):
    if os.name != "posix":
        raise PolicyError("operator policy writes require a POSIX host")
    import fcntl

    path = _state_file(state_name)
    ensure_private_directory(path.parent)
    parent = path.parent.stat()
    if parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
        raise PolicyError("operator state directory must be owned by the current user")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PolicyError(f"expected a private operator lock: {path}")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _audit_key(*, create=False):
    path = _state_file("audit.key")
    try:
        raw = _read_private(path, limit=1024)
    except FileNotFoundError:
        if not create:
            raise PolicyError("missing audit key")
        _new_key(path)
        raw = _read_private(path, limit=1024)
    if len(raw) != 32:
        raise PolicyError("audit key must contain 32 bytes")
    return raw


def _canonical(record):
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _event_digest(record, key):
    return hmac.new(key, _canonical(record), hashlib.sha256).hexdigest()


def _event_load(line, key):
    try:
        if len(line) > _EVENT_LIMIT or not line.endswith(b"\n"):
            raise ValueError("incomplete or oversized audit record")
        record = json.loads(line)
        digest = record.pop("digest")
        if not isinstance(digest, str) or not hmac.compare_digest(digest, _event_digest(record, key)):
            raise ValueError("audit record authentication failed")
        return record, digest
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError) as exc:
        raise PolicyError("invalid audit record") from exc


def _audit_open(*, append=False):
    path = _state_file("audit.jsonl")
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT if append else os.O_RDONLY
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PolicyError(f"expected a private audit log: {path}")
        return os.fdopen(fd, "a+b" if append else "rb")
    except BaseException:
        os.close(fd)
        raise


def _audit_last(stream, key):
    size = stream.seek(0, os.SEEK_END)
    if not size:
        return 0, _GENESIS
    stream.seek(max(0, size - _EVENT_LIMIT - 1))
    tail = stream.read()
    if not tail.endswith(b"\n"):
        raise PolicyError("audit log ends with an incomplete record")
    line = tail[:-1].rsplit(b"\n", 1)[-1] + b"\n"
    item, digest = _event_load(line, key)
    if type(item.get("sequence")) is not int or item["sequence"] < 1:
        raise PolicyError("invalid audit sequence")
    return item["sequence"], digest


def audit(event, *, profile=None, **metadata):
    profile = require_valid() if profile is None else profile
    if not profile.audit_enabled:
        return
    # Record structural metadata only. Arguments, output and user text can contain secrets.
    fields = {name: metadata[name] for name in ("tool", "decision", "status", "reason_code")
              if name in metadata and isinstance(metadata[name], str)
              and _IDENTIFIER.fullmatch(metadata[name])}
    with _locked("audit.lock"):
        key = _audit_key(create=not _state_file("audit.jsonl").exists())
        with _audit_open(append=True) as stream:
            number, previous = _audit_last(stream, key)
            record = {"sequence": number + 1, "timestamp": time.time(), "event":
                      event if isinstance(event, str) and _IDENTIFIER.fullmatch(event) else "operator",
                      "workspace": str(profile.workspace), "environment": profile.environment,
                      "profile": profile.name, "previous": previous, **fields}
            record["digest"] = _event_digest(record, key)
            line = _canonical(record) + b"\n"
            if len(line) > _EVENT_LIMIT:
                raise PolicyError("audit record exceeds its size limit")
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())


def _verify_audit(expected):
    sequence, previous = 0, _GENESIS
    path = _state_file("audit.jsonl")
    if path.exists() or path.is_symlink():
        with _locked("audit.lock"):
            key = _audit_key()
            with _audit_open() as stream:
                while line := stream.readline(_EVENT_LIMIT + 1):
                    item, digest = _event_load(line, key)
                    sequence += 1
                    if item.get("sequence") != sequence or item.get("previous") != previous:
                        raise PolicyError(f"audit chain failed at record {sequence}")
                    previous = digest
    if expected is not None and not hmac.compare_digest(previous, expected):
        raise PolicyError("audit head differs from the expected digest")
    return {"records": sequence, "head": previous}


def cli(argv):
    parser = argparse.ArgumentParser(prog="ic policy", description="Manage operator workspace policies")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("show", "grant", "audit", "digest", "init-signing-key"):
        sub = commands.add_parser(name)
        sub.add_argument("--json", action="store_true")
        sub.add_argument("--cwd", type=Path)
        if name == "grant":
            sub.add_argument("--tool", required=True, choices=sorted(_GRANT_TOOLS))
            sub.add_argument("--target", required=True)
            sub.add_argument("--minutes", type=int, default=30)
        if name == "audit":
            sub.add_argument("--expect-head")
        if name == "digest":
            sub.add_argument("file", type=Path)
            sub.add_argument("--sign", action="store_true")
    args = parser.parse_args(argv)
    STATE.JSON_MODE = args.json
    profile = require_valid(args.cwd)
    if args.command == "show":
        report = {"profile": profile.name, "workspace": str(profile.workspace),
                  "environment": profile.environment, "read_only": profile.read_only,
                  "grants_required": profile.require_grants, "extensions_blocked": profile.block_extensions,
                  "extension_digests_required": profile.extension_digests is not None,
                  "signed_extensions_required": profile.require_signed_extensions,
                  "audit_enabled": profile.audit_enabled,
                  "active_grants": sum(grant.current() for grant in profile.grants)}
    elif args.command == "audit":
        report = _verify_audit(args.expect_head)
    elif args.command == "digest":
        root = Path(args.cwd or STATE.CWD).resolve()
        raw_path = (root / args.file.expanduser()).absolute()
        normalized = Path(os.path.normpath(str(raw_path)))
        if normalized.resolve() != normalized or raw_path.resolve(strict=True) != normalized:
            raise PolicyError("extension paths must resolve without aliases or symlinks")
        path = normalized
        stream, _ = _open_regular(path)
        digest = hashlib.sha256()
        with stream:
            for chunk in iter(lambda: stream.read(64 * 1024), b""):
                digest.update(chunk)
        report = {"path": str(path), "sha256": digest.hexdigest()}
        if args.sign:
            report["hmac_sha256"] = _signature(profile, path, report["sha256"])
    elif args.command == "init-signing-key":
        with _locked("policy.lock"):
            path = _state_file("extension-signing.key")
            _new_key(path)
        report = {"path": str(path)}
    else:
        if args.minutes <= 0:
            parser.error("--minutes must be a positive integer")
        try:
            expires = datetime.now(timezone.utc) + timedelta(minutes=args.minutes)
        except OverflowError as exc:
            raise PolicyError("grant expiry is outside the supported date range") from exc
        workspace = Path(args.cwd or STATE.CWD).resolve()
        with _locked("policy.lock"):
            document = _document()
            profile = _select(document, workspace, profile.environment)
            if profile.name not in document.get("profiles", {}) or profile.read_only:
                raise PolicyError("select a configured writable workspace profile to add a grant")
            target = _grant_target(args.tool, args.target, profile.workspace)
            entry = document["profiles"][profile.name]
            grants = entry.setdefault("grants", [])
            entry["grants"] = [row for row in grants if (row["tool"], _grant_target(
                row["tool"], row["target"], profile.workspace)) != (args.tool, target)]
            entry["grants"].append({"tool": args.tool, "target": target, "expires_at": expires.isoformat()})
            write_private_json(_state_file("policy.json"), document)
        audit("grant_created", profile=profile, tool=args.tool)
        report = {"profile": profile.name, "tool": args.tool, "expires_at": expires.isoformat()}
    if args.json:
        _emit({"type": "policy", **report})
    else:
        for key, value in report.items():
            print(sanitize_display_text(_redact(f"{key}  {value}")))
    return 0
