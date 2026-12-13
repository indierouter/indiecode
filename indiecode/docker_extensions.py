"""Snapshot operator-provisioned user extensions for Docker workers."""

import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path

from .state import STATE


_SETTING = "INDIECODE_SERVER_SANDBOX_EXTENSIONS_DIR"
_CONFIG_FILES = ("hooks.json", "mcp.json")
_MAX_FILES = 64
_MAX_FILE_BYTES = 256 * 1024
_MAX_TOTAL_BYTES = 1024 * 1024


def _is_plugin(name: str) -> bool:
    return name.endswith(".py") and not name.startswith("_")


def _validate_path(path: str) -> None:
    if not isinstance(path, str):
        raise ValueError("invalid Docker worker extension path")
    if path in _CONFIG_FILES:
        return
    parts = path.split("/")
    if (len(parts) != 2 or parts[0] != "plugins" or not _is_plugin(parts[1])
            or "\\" in parts[1] or not parts[1].isprintable() or len(parts[1].encode("utf-8")) > 255):
        raise ValueError("invalid Docker worker extension path")


def _validate_contents(path: str, contents: str) -> None:
    if path in _CONFIG_FILES:
        try:
            value = json.loads(contents)
        except (ValueError, RecursionError):
            raise ValueError(f"Docker worker extension {path} must contain a JSON object") from None
        if not isinstance(value, dict):
            raise ValueError(f"Docker worker extension {path} must contain a JSON object")


@contextmanager
def _open_directory(path: Path):
    """Open an absolute directory without following symlinks in its path."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _check_owner(info: os.stat_result, label: str) -> None:
    if info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
        raise ValueError(f"{label} must be owned by root or the server user and writable only by its owner")


def _check_file(info: os.stat_result, path: str) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"Docker worker extension {path} must be a regular file with a single link")
    _check_owner(info, f"Docker worker extension {path}")


def _read_snapshot(source: int) -> dict[str, str]:
    files: dict[str, str] = {}
    remaining = _MAX_TOTAL_BYTES

    def read(directory: int, name: str, path: str, *, optional: bool = False) -> None:
        nonlocal remaining
        _validate_path(path)
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            if optional:
                return
            raise
        _check_file(info, path)
        if len(files) == _MAX_FILES:
            raise ValueError(f"Docker worker extensions exceed {_MAX_FILES} files")
        limit = min(remaining, _MAX_FILE_BYTES)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            _check_file(before, path)
            if before.st_size > limit:
                raise ValueError(f"Docker worker extension {path} exceeds the snapshot size limit")
            raw = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
        if len(raw) > limit:
            raise ValueError(f"Docker worker extension {path} exceeds the snapshot size limit")
        if (info.st_ino, info.st_dev, info.st_ctime_ns) != (before.st_ino, before.st_dev, before.st_ctime_ns) or (
                before.st_ctime_ns != after.st_ctime_ns or len(raw) != before.st_size):
            raise ValueError(f"Docker worker extension {path} changed while being read")
        try:
            contents = raw.decode("utf-8")
        except UnicodeError:
            raise ValueError(f"Docker worker extension {path} must be UTF-8") from None
        _validate_contents(path, contents)
        files[path] = contents
        remaining -= len(raw)

    _check_owner(os.fstat(source), _SETTING)
    for name in _CONFIG_FILES:
        read(source, name, name, optional=True)

    try:
        plugins = os.open("plugins", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=source)
    except FileNotFoundError:
        return files
    try:
        _check_owner(os.fstat(plugins), "Docker worker extensions plugins directory")
        with os.scandir(plugins) as entries:
            for entry in entries:
                if _is_plugin(entry.name):
                    read(plugins, entry.name, f"plugins/{entry.name}")
    finally:
        os.close(plugins)
    return files


def load_extensions(workspace: Path, home: Path) -> dict[str, str]:
    """Read a bounded snapshot at startup, without importing any extensions."""
    setting = os.environ.get(_SETTING, "").strip()
    if not setting:
        return {}
    try:
        source = Path(setting).expanduser()
        if not source.is_absolute() or ".." in source.parts:
            raise ValueError(f"{_SETTING} must be an absolute path without '..' components")
        source = Path("/", *source.parts[1:])
        workspace = workspace.resolve()
        if source.is_relative_to(workspace) or workspace.is_relative_to(source):
            raise ValueError(f"{_SETTING} and the Docker workspace must be separate directory trees")
        if home.resolve().is_relative_to(source):
            raise ValueError(f"{_SETTING} must be a dedicated directory outside the server home's ancestors")
        with _open_directory(source) as fd:
            return _read_snapshot(fd)
    except OSError as error:
        raise ValueError(f"could not read {_SETTING}: {error.strerror}") from None
    except RuntimeError:
        raise ValueError(f"could not resolve {_SETTING}") from None


def install_extensions(files: dict[str, str]) -> None:
    """Install a validated snapshot in the worker's private Indiecode home."""
    if not isinstance(files, dict) or len(files) > _MAX_FILES:
        raise ValueError("invalid Docker worker extension snapshot")
    encoded = {}
    remaining = _MAX_TOTAL_BYTES
    for path, contents in files.items():
        _validate_path(path)
        if not isinstance(contents, str) or len(contents) > _MAX_FILE_BYTES:
            raise ValueError(f"invalid or oversized Docker worker extension {path}")
        try:
            raw = contents.encode("utf-8")
        except UnicodeError:
            raise ValueError(f"Docker worker extension {path} must be UTF-8") from None
        if len(raw) > min(_MAX_FILE_BYTES, remaining):
            raise ValueError(f"Docker worker extension {path} exceeds the snapshot size limit")
        _validate_contents(path, contents)
        encoded[path] = raw
        remaining -= len(raw)
    if not encoded:
        return

    try:
        with _open_directory(STATE.HARNESS_HOME) as home:
            if any(path.startswith("plugins/") for path in encoded):
                os.mkdir("plugins", mode=0o700, dir_fd=home)
            for path, raw in encoded.items():
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=home)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
    except OSError as error:
        raise ValueError(f"could not install Docker worker extensions: {error.strerror}") from None
