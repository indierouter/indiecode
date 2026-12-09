"""Shared filesystem synchronization and private atomic JSON writes."""
import json
import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------- file mutation locks
# pi-style: serialize mutations per file (keyed by realpath); different files
# proceed in parallel. Protects parallel subagents from clobbering each other.

_file_locks: dict[str, threading.Lock] = {}
_file_locks_guard = threading.Lock()

def file_lock(path: str) -> threading.Lock:
    try:
        key = str(Path(path).resolve())
    except OSError:
        key = str(path)
    with _file_locks_guard:
        lock = _file_locks.get(key)
        if lock is None:
            lock = _file_locks[key] = threading.Lock()
        return lock

def write_private_json(path: Path, data: dict):
    """Atomic 0600 JSON write; concurrent writers serialize per path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(str(path)):
        fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=1)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass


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
        return cls(text, ok=not failed, error=text if failed else None,
                   metadata=metadata)

    def __str__(self):
        return self.text


__all__ = ["ToolResult", "file_lock", "write_private_json"]
