"""Shared filesystem synchronization and private atomic JSON writes."""
import json
import os
import re
import tempfile
import threading
import weakref
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------- file mutation locks
# pi-style: serialize mutations per file (keyed by realpath); different files
# proceed in parallel. Protects parallel subagents from clobbering each other.

_file_locks = weakref.WeakValueDictionary()
_file_locks_guard = threading.Lock()

def file_lock(path: str | Path):
    try:
        key = str(Path(path).resolve())
    except (OSError, RuntimeError):
        key = str(path)
    with _file_locks_guard:
        lock = _file_locks.get(key)
        if lock is None:
            lock = _file_locks[key] = threading.RLock()
        return lock

def ensure_private_directory(path: Path):
    """Create missing state directories with private permissions."""
    if not path.parent.is_dir():
        ensure_private_directory(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)

def write_private_text(path: Path, text: str):
    """Atomically replace a private UTF-8 state file under its path lock."""
    ensure_private_directory(path.parent)
    with file_lock(path):
        fd, tmp = tempfile.mkstemp(prefix=".indiecode-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                if hasattr(os, "fchmod"):
                    os.fchmod(f.fileno(), 0o600)
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

def write_private_json(path: Path, data: dict):
    """Atomic 0600 JSON write; concurrent writers serialize per path."""
    write_private_text(path, json.dumps(data, indent=1) + "\n")


@dataclass
class ToolResult:
    text: str
    ok: bool = True
    error: str | None = None
    metadata: dict = field(default_factory=dict)

    @classmethod
    def failure(cls, text: str, **metadata):
        return cls(str(text), ok=False, error=str(text), metadata=metadata)

    @classmethod
    def from_text(cls, text, **metadata):
        text = str(text)
        failed = text.startswith("ERROR:")
        if metadata.get("tool") in (None, "bash"):
            exit_status = re.match(r"\[exit (-?[0-9]{1,10})\](?:\r?\n|$)", text)
            if exit_status:
                code = int(exit_status[1])
                metadata["exit_code"] = code
                failed = code != 0
        return cls(text, ok=not failed, error=text if failed else None,
                   metadata=metadata)

    def __str__(self):
        return self.text


__all__ = ["ToolResult", "ensure_private_directory", "file_lock", "write_private_json", "write_private_text"]
