"""Git checkpoints and private, resumable JSONL session persistence."""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from .providers import UsageStats
from .state import BUILTIN_PROVIDERS, STATE, _log
from .tools.common import ensure_private_directory, file_lock

try:
    import fcntl
except ImportError:
    fcntl = None

# ---------------------------------------------------------------- git checkpoints
# Auto-snapshot the working tree before each turn using pure plumbing: a
# SCRATCH index (GIT_INDEX_FILE) + read-tree/write-tree/commit-tree/update-ref.
# HEAD, the user's index (staged work), the stash list, branches and the
# remote are never touched. Untracked files ARE captured (git add -A respects
# .gitignore); deletions vs HEAD are captured because the scratch index is
# seeded with read-tree HEAD first. /rewind restores files but never deletes
# anything created after the snapshot (reported instead) — a rewind must not
# destroy data the snapshot never knew about.

CKPT_REF_PREFIX = "refs/indiecode"
CKPT_KEEP = 20            # refs retained per session (older refs deleted;
                           # their objects are then gc-able by git itself)
_CKPT_SEQ = 0             # per-process turn counter
_CKPT_SEQ_LOCK = threading.Lock()

def _sanitized_git_env(env_extra: dict | None = None) -> dict:
    """Build subprocess env for git. Strips API keys and dangerous diff env hooks."""
    env = dict(os.environ)
    for k in ("INDIECODE_SERVER_API_KEY", "INDIECODE_WORKER_PROMPT",
              "GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS"):
        env.pop(k, None)
    if not STATE.BASH_INHERIT_API_KEYS:
        strip_vars = {"INDIECODE_API_KEY", "HARNESS_API_KEY"}
        for cfg in BUILTIN_PROVIDERS.values():
            if cfg.get("api_key_env"):
                strip_vars.add(cfg["api_key_env"])
        for cfg in STATE.PROVIDERS.values():
            if cfg.get("api_key_env"):
                strip_vars.add(cfg["api_key_env"])
        for k in strip_vars:
            env.pop(k, None)
    if env_extra:
        env.update(env_extra)
    return env

def _git(args: list, cwd, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = _sanitized_git_env(env_extra)
    result = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "diff.external=", *args],
        cwd=str(cwd), stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=30)
    result.stdout = result.stdout.decode("utf-8", "surrogateescape")
    result.stderr = result.stderr.decode("utf-8", "surrogateescape")
    return result

def git_repo_root(cwd=None) -> Path | None:
    cwd = cwd or STATE.CWD
    try:
        r = _git(["rev-parse", "--show-toplevel"], cwd)
        if r.returncode == 0 and r.stdout:
            return Path(r.stdout.rstrip("\n"))
    except (OSError, subprocess.SubprocessError):
        pass
    return None

def _git_dir(root: Path) -> Path:
    r = _git(["rev-parse", "--absolute-git-dir"], root)
    if r.returncode != 0 or not r.stdout.strip():
        raise OSError(r.stderr.strip() or "cannot locate the Git directory")
    return Path(r.stdout.rstrip("\n"))

@contextmanager
def _scratch(root: Path):
    """Give each Git operation a fresh index, including concurrent calls in one process."""
    with tempfile.TemporaryDirectory(prefix="indiecode-scratch-", dir=_git_dir(root)) as tmp:
        yield {"GIT_INDEX_FILE": str(Path(tmp) / "index")}

def git_checkpoint(stem: str, seq: int, cwd=None, *, keep_ref: str | None = None) -> str | None:
    """Snapshot the tree and publish a unique, chronologically sortable ref."""
    cwd = cwd or STATE.CWD
    if not STATE.CHECKPOINTS_ENABLED:
        return None
    if not stem:
        return None
    root = git_repo_root(cwd)
    if root is None:
        return None
    seconds, nanos = divmod(time.time_ns(), 1_000_000_000)
    ref = f"{CKPT_REF_PREFIX}/{stem}/{seconds:010d}.{nanos:09d}-{seq:04d}-{uuid.uuid4().hex[:12]}"
    try:
        with _scratch(root) as env:
            def g(*args):
                return _git(list(args), root, env)

            head = g("rev-parse", "--verify", "--quiet", "HEAD")
            if head.returncode == 0:
                parent = head.stdout.strip()
                seeded = g("read-tree", parent)
            elif head.returncode == 1 and g("symbolic-ref", "--quiet", "HEAD").returncode == 0:
                parent = None
                seeded = g("read-tree", "--empty")
            else:
                return None
            if seeded.returncode != 0 or g("add", "-A", "--", ":/").returncode != 0:
                return None
            tree = g("write-tree")
            if tree.returncode != 0 or not tree.stdout.strip():
                return None
            commit_args = [tree.stdout.strip(), "-m", f"indiecode checkpoint {seq}"]
            if parent:
                commit_args += ["-p", parent]
            commit = g("-c", "user.name=indiecode", "-c", "user.email=checkpoint@indiecode.invalid",
                       "commit-tree", *commit_args)
            if (commit.returncode != 0 or not commit.stdout.strip()
                    or g("update-ref", ref, commit.stdout.strip(), "").returncode != 0):
                return None
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        _ckpt_retire_old(root, stem, keep_ref=keep_ref, new_ref=ref)
    except (OSError, subprocess.SubprocessError):
        pass
    return ref

def ckpt_refs(stem: str, cwd=None) -> list:
    """Sorted (oldest first) checkpoint refs for a session stem."""
    cwd = cwd or STATE.CWD
    root = git_repo_root(cwd)
    if root is None or not stem:
        return []
    try:
        r = _git(["for-each-ref", "--format=%(refname)",
                  f"{CKPT_REF_PREFIX}/{stem}/"], root)
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted(l for l in r.stdout.splitlines() if l.strip()) if r.returncode == 0 else []

def _ckpt_retire_old(root: Path, stem: str, keep_ref: str | None = None, new_ref: str | None = None):
    refs = ckpt_refs(stem, cwd=root)
    excess = len(refs) - CKPT_KEEP
    if excess <= 0:
        return
    protected = {r for r in (keep_ref, new_ref) if r}
    for old in refs:
        if excess <= 0:
            break
        if old in protected:
            continue
        _git(["update-ref", "-d", old], root)
        excess -= 1

def _tree_paths(root: Path, ref: str) -> dict[str, str]:
    tree = _git(["ls-tree", "-r", "-z", ref], root)
    if tree.returncode != 0:
        raise OSError(tree.stderr.strip() or f"cannot list files in {ref}")
    paths = {}
    for entry in tree.stdout.split("\0"):
        if entry:
            info, path = entry.split("\t", 1)
            paths[path] = info.split(" ", 1)[0]
    return paths

def _check_checkout_paths(root: Path, paths: dict[str, str]):
    """Detect file/directory conflicts before checkout-index can remove working-tree paths."""
    checked = set()
    for rel, mode in paths.items():
        target = root / rel
        for parent in reversed(target.relative_to(root).parents):
            if parent in checked:
                continue
            full = root / parent
            try:
                if not stat.S_ISDIR(full.lstat().st_mode):
                    raise OSError(f"checkout is blocked by {full}")
            except FileNotFoundError:
                pass
            checked.add(parent)
        try:
            if mode != "160000" and stat.S_ISDIR(target.lstat().st_mode):
                raise OSError(f"checkout is blocked by directory {target}")
        except FileNotFoundError:
            pass

def _extra_stat(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)

def _remove_extra(root: Path, rel: str, expected: tuple):
    """Unlink a saved extra by its pathname, without following symlinks."""
    target = root / rel
    if not stat.S_ISREG(expected[2]) and not stat.S_ISLNK(expected[2]):
        raise OSError(f"cannot remove {target}: file type is not supported")
    if os.unlink not in os.supports_dir_fd:
        if target.parent.resolve() != target.parent or _extra_stat(target.lstat()) != expected:
            raise OSError(f"cannot remove {target}: path changed during rewind")
        target.unlink()
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in Path(rel).parts[:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        current = os.stat(target.name, dir_fd=fd, follow_symlinks=False)
        if _extra_stat(current) != expected:
            raise OSError(f"cannot remove {target}: file changed during rewind")
        os.unlink(target.name, dir_fd=fd)
    finally:
        os.close(fd)

def _checkout_tree(root: Path, commit: str):
    with _scratch(root) as env:
        loaded = _git(["read-tree", commit], root, env)
        if loaded.returncode != 0:
            raise OSError(loaded.stderr.strip() or "cannot read the checkpoint tree")
        checked_out = _git(["checkout-index", "-a", "-f"], root, env)
        if checked_out.returncode != 0:
            raise OSError(checked_out.stderr.strip() or "cannot check out the checkpoint tree")

def _restore_and_publish(root: Path, commit: str, pre: str, new_paths: list, publish, rollback=None):
    """Restore the tree and publish the session journal under the same lock."""
    for rel in new_paths:
        if os.path.lexists(root / rel):
            raise OSError(f"the safety checkpoint did not capture {root / rel}")
    try:
        _checkout_tree(root, commit)
        publish(pre)
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt) as e:
        tree_err = None
        try:
            _checkout_tree(root, pre)
            for rel in new_paths:
                path = root / rel
                if os.path.lexists(path):
                    _remove_extra(root, rel, _extra_stat(path.lstat()))
        except (OSError, subprocess.SubprocessError) as recovery:
            tree_err = recovery
        if rollback is not None:
            try:
                rollback()
            except OSError as rb_err:
                tree_err = tree_err or rb_err
        if tree_err is not None:
            raise OSError(f"{e}. Restoring the safety checkpoint also failed ({tree_err})") from e
        raise OSError(f"{str(e) or 'interrupted'}. Restored the pre-rewind working tree") from e

def git_rewind(ref: str, cwd=None, hard: bool = False, *, publish=None, rollback=None) -> str:
    """Restore working-tree files from a checkpoint ref (scratch index +
    checkout-index; the user's index/HEAD stay untouched). Files created after
    the checkpoint are kept and reported. Takes a pre-rewind safety checkpoint
    first, so a rewind is itself rewindable."""
    cwd = cwd or STATE.CWD
    root = git_repo_root(cwd)
    if root is None:
        return "ERROR: not a git repository — checkpoints unavailable"
    pre = None
    try:
        with file_lock(root / ".git"):
            rev = _git(["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"], root)
            if rev.returncode != 0 or not rev.stdout.strip():
                return f"ERROR: invalid rewind ref: {ref}"
            commit = rev.stdout.strip()
            snap = _tree_paths(root, commit)
            _check_checkout_paths(root, snap)
            stem = (ref[len(CKPT_REF_PREFIX) + 1:].partition("/")[0]
                    if ref.startswith(CKPT_REF_PREFIX + "/") else "rewind")
            pre = git_checkpoint(stem, 9999, cwd=root, keep_ref=ref)
            if not pre:
                return "ERROR: rewind requires a pre-rewind safety checkpoint"
            saved = _tree_paths(root, pre)
            extras = sorted(saved.keys() - snap.keys())
            versions = ({rel: _extra_stat((root / rel).lstat())
                         for rel in extras if saved[rel] != "160000"} if hard else {})
            kept_gitlinks = [rel for rel in extras if saved[rel] == "160000"] if hard else []
            new_paths = sorted(rel for rel in snap.keys() - saved.keys() if snap[rel] != "160000")
            for rel in new_paths:
                if os.path.lexists(root / rel):
                    raise OSError(f"the safety checkpoint did not capture {root / rel}")
            if publish is None:
                _checkout_tree(root, commit)
            else:
                _restore_and_publish(root, commit, pre, new_paths, publish, rollback=rollback)
            failed = []
            for rel, version in versions.items():
                try:
                    _remove_extra(root, rel, version)
                except OSError as e:
                    failed.append(str(e))
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        recovery = f"\n(pre-rewind state saved as {pre})" if pre else ""
        return f"ERROR: rewind failed: {e}{recovery}"
    if failed:
        return (f"ERROR: restored {ref} but could not delete {len(failed)} file(s): "
                + "; ".join(failed[:10]) + f"\n(pre-rewind state saved as {pre})")
    msg = [f"rewound working tree to {ref}" +
           (f" (hard: deleted {len(versions)} post-checkpoint file(s))" if hard else ""),
           f"(pre-rewind state saved as {pre})"]
    if hard:
        if kept_gitlinks:
            shown = ", ".join(kept_gitlinks[:10]) + (" …" if len(kept_gitlinks) > 10 else "")
            msg.append(f"kept {len(kept_gitlinks)} submodule/gitlink(s) (NOT deleted): {shown}")
        return "\n".join(msg)
    if extras:
        shown = ", ".join(extras[:10]) + (" …" if len(extras) > 10 else "")
        msg.append(f"kept {len(extras)} file(s) created after the checkpoint "
                   f"(NOT deleted): {shown}")
    return "\n".join(msg)

def _turn_summary(ckpt_ref: str, cwd=None) -> str:
    """One-line post-turn footer: tracked changes vs the turn-start checkpoint
    + untracked count (git's own bookkeeping — nothing tracked by the harness)."""
    cwd = cwd or STATE.CWD
    root = git_repo_root(cwd)
    if root is None:
        return ""
    d = _git(["diff", "--stat", ckpt_ref, "--", ":/"], root)
    stat = d.stdout.strip().splitlines()
    untracked = _git(["ls-files", "--others", "--exclude-standard"], root)
    n_new = len([l for l in untracked.stdout.splitlines() if l.strip()])
    parts = []
    if len(stat) > 1 and stat[-1].strip():
        parts.append(stat[-1].strip())
    elif len(stat) <= 1:
        parts.append("no tracked changes")
    if n_new:
        parts.append(f"{n_new} untracked file(s)")
    return ", ".join(parts)

def _session_stem(session) -> str:
    try:
        return Path(str(getattr(session, "path", "")).replace("\\", "/")).stem or ""
    except Exception:
        return ""

def _ckpt_next_seq() -> int:
    global _CKPT_SEQ
    with _CKPT_SEQ_LOCK:
        _CKPT_SEQ += 1
        return _CKPT_SEQ

# ---------------------------------------------------------------- sessions

def _session_lock_path(path: Path) -> Path:
    return path.with_suffix(".lock")

def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True

def _session_lock_active(path: Path) -> bool:
    lock = _session_lock_path(path)
    try:
        with _open_session_lock(lock) as f:
            return _pid_alive(int(f.read(32).strip()))
    except (OSError, ValueError):
        return False

def _open_session_lock(path: Path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"invalid session lock: {path}")
        return os.fdopen(fd, encoding="ascii", errors="replace")
    except BaseException:
        os.close(fd)
        raise

def _claim_session_lock(path: Path):
    lock = _session_lock_path(path)
    fd, name = tempfile.mkstemp(prefix=".indiecode-lock-", dir=lock.parent)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(str(os.getpid()))
        with file_lock(lock):
            try:
                os.link(name, lock)
                return
            except FileExistsError:
                pass
            try:
                with _open_session_lock(lock) as existing:
                    if fcntl is not None:
                        fcntl.flock(existing, fcntl.LOCK_EX)
                    info = os.fstat(existing.fileno())
                    if not os.path.samestat(info, lock.lstat()):
                        raise FileExistsError(lock)
                    try:
                        pid = int(existing.read(32).strip())
                    except ValueError:
                        pid = 0
                    if _pid_alive(pid):
                        raise FileExistsError(lock)
                    lock.unlink()
            except FileNotFoundError:
                pass
            os.link(name, lock)
    except FileExistsError as e:
        raise RuntimeError(f"session is active: {path}") from e
    finally:
        Path(name).unlink(missing_ok=True)

def _unlink_stale_lock(lock: Path) -> bool:
    """Safely remove a stale session .lock file if its owning PID is no longer alive."""
    try:
        with file_lock(lock):
            with _open_session_lock(lock) as existing:
                if fcntl is not None:
                    fcntl.flock(existing, fcntl.LOCK_EX)
                info = os.fstat(existing.fileno())
                if not os.path.samestat(info, lock.lstat()):
                    return False
                try:
                    pid = int(existing.read(32).strip())
                except ValueError:
                    pid = 0
                if _pid_alive(pid):
                    return False
                lock.unlink()
                return True
    except OSError:
        return False

def _session_records(path: Path, stop: int | None = None):
    with path.open("rb") as f:
        offset = 0
        for line in f:
            start, offset = offset, offset + len(line)
            if stop is not None and start >= stop:
                break
            if not line.strip():
                continue
            try:
                entry = json.loads(line.decode("utf-8", errors="replace"))
            except (ValueError, RecursionError):
                entry = None
            yield start, entry if isinstance(entry, dict) else None

def _session_entries(path: Path):
    for _, entry in _session_records(path):
        yield entry

def read_session_usage(path: Path) -> UsageStats:
    usage = UsageStats()
    try:
        for entry in _session_entries(path):
            if entry and entry.get("type") == "usage" and isinstance(entry.get("totals"), dict):
                t = entry["totals"]
                try:
                    snapshot = UsageStats()
                    snapshot.prompt_tokens = int(t.get("prompt_tokens") or 0)
                    snapshot.completion_tokens = int(t.get("completion_tokens") or 0)
                    snapshot.total_tokens = int(t.get("total_tokens") or 0)
                    snapshot.requests = int(t.get("requests") or 0)
                    snapshot.cache_creation_input_tokens = int(t.get("cache_creation_input_tokens") or 0)
                    snapshot.cache_read_input_tokens = int(t.get("cache_read_input_tokens") or 0)
                    if t.get("cost_usd") is not None:
                        snapshot.cost_usd = float(t["cost_usd"])
                        snapshot.cost_known = True
                except (TypeError, ValueError, OverflowError):
                    continue
                usage = snapshot
    except OSError:
        pass
    return usage

def read_session_codemode_store(path: Path) -> dict:
    store = {}
    try:
        for entry in _session_entries(path):
            if entry and entry.get("type") == "codemode_store" and isinstance(entry.get("store"), dict):
                store = dict(entry["store"])
    except OSError:
        pass
    return store

class Session:
    def __init__(self, path: Path | None = None, messages: list | None = None):
        self.path = path or self._new_path()
        ensure_private_directory(self.path.parent)
        self._closed = False
        self._lock = _session_lock_path(self.path)
        self._write_lock = threading.RLock()
        self._pending_prompt = None
        _claim_session_lock(self.path)
        self._fp = None
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            flags |= getattr(os, "O_NONBLOCK", 0)
            if path is None:
                flags |= os.O_EXCL
            self._fp = os.fdopen(os.open(self.path, flags, 0o600), "a", encoding="utf-8")
            if not stat.S_ISREG(os.fstat(self._fp.fileno()).st_mode):
                raise OSError(f"not a regular session file: {self.path}")
            if hasattr(os, "fchmod"):
                os.fchmod(self._fp.fileno(), 0o600)
            self._separate_line = False
            if os.fstat(self._fp.fileno()).st_size:
                with self.path.open("rb") as existing:
                    existing.seek(-1, os.SEEK_END)
                    self._separate_line = existing.read(1) != b"\n"
            self._initialize(messages)
        except BaseException:
            if self._fp is not None:
                self._fp.close()
            self._lock.unlink(missing_ok=True)
            raise

    def _initialize(self, messages):
        self.usage = read_session_usage(self.path) if messages is not None else UsageStats()
        self.codemode_store = read_session_codemode_store(self.path) if messages is not None else {}
        self.todo_state = []
        from . import core as _core
        self.trusted = bool(STATE.SESSION_TRUST)
        self.denials = 0
        if messages is None:
            self.messages = [{"role": "system",
                              "content": STATE.SYSTEM_PROMPT or _core.build_system_prompt()}]
            head = ""
            try:
                r = _git(["rev-parse", "HEAD"], STATE.CWD)
                head = r.stdout.strip() if r.returncode == 0 else ""
            except Exception:
                pass
            self._write({"type": "header", "version": 2, "model": STATE.MODEL,
                         "cwd": str(STATE.CWD), "repo_head": head or None,
                         "started": datetime.now(timezone.utc).isoformat()})
        else:
            self.messages = messages

    @staticmethod
    def _new_path() -> Path:
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')
        return STATE.SESSION_DIR / f"{stamp}_{os.getpid()}_{uuid.uuid4().hex}.jsonl"

    def _write(self, entry: dict):
        with self._write_lock:
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            if self._separate_line:
                self._fp.write("\n")
                self._fp.flush()
                self._separate_line = False
            message = entry.get("message")
            prompt = (entry.get("type") == "message" and isinstance(message, dict)
                      and message.get("role") == "user")
            offset = os.fstat(self._fp.fileno()).st_size if prompt else None
            self._fp.write(line)
            self._fp.flush()
            self._pending_prompt = (offset, message) if prompt else None

    def sync(self):
        with self._write_lock:
            if not self._closed:
                self._fp.flush()
                try:
                    os.fsync(self._fp.fileno())
                except OSError:
                    pass

    def append(self, entry: dict):
        self._write(entry)

    def rewind_boundary(self, messages: list) -> int | None:
        """Pair a new turn with the journal position before its user message."""
        with self._write_lock:
            pending, self._pending_prompt = self._pending_prompt, None
            if pending is not None and messages is self.messages and messages[-1:] == [pending[1]]:
                return pending[0]
        return None

    def record_turn_checkpoint(self, ref: str, cwd, boundary: int | None):
        record = {"type": "checkpoint", "ref": ref}
        root = git_repo_root(cwd) if boundary is not None else None
        if root is not None:
            record.update(conversation_offset=boundary, worktree=str(root))
        self.append(record)

    def rewind_points(self, root: Path, refs: list[str]) -> dict[str, int]:
        """Find available checkpoint boundaries on the current conversation branch."""
        available = set(refs)
        points = {}
        for offset, entry in _session_records(self.path):
            if not entry:
                continue
            boundary = entry.get("conversation_offset")
            if type(boundary) is not int or not 0 <= boundary < offset:
                continue
            if entry.get("type") == "checkpoint" and entry.get("worktree") == str(root):
                ref = entry.get("ref")
                if isinstance(ref, str) and ref in available:
                    points[ref] = boundary
        return points

    def full_rewind(self, ref: str, root: Path, boundary: int) -> tuple[str, bool]:
        """Back up both sides and publish the shortened journal after Git succeeds."""
        with self._write_lock:
            if self._closed:
                return "ERROR: cannot rewind a closed session", False
            if not STATE.CHECKPOINTS_ENABLED:
                return "ERROR: full rewind requires checkpoints to be enabled", False
            backup = self._new_path()
            replacement = new_fp = None
            published = publish_succeeded = committed = False
            restored = None

            def _journal_replaced() -> bool:
                if published:
                    return True
                if new_fp is None:
                    return False
                try:
                    return os.path.samestat(os.fstat(new_fp.fileno()), self.path.lstat())
                except OSError:
                    return False

            def _restore_journal():
                nonlocal published, publish_succeeded
                if not _journal_replaced():
                    return
                rfd, rname = tempfile.mkstemp(prefix=".indiecode-rewind-restore-", dir=self.path.parent)
                rpath = Path(rname)
                rfp = None
                try:
                    with os.fdopen(rfd, "wb") as dst, backup.open("rb") as src:
                        shutil.copyfileobj(src, dst)
                        dst.flush()
                        os.fsync(dst.fileno())
                    rfp = rpath.open("a", encoding="utf-8")
                    os.replace(rpath, self.path)
                    old_fp, self._fp, rfp = self._fp, rfp, None
                    published = False
                    publish_succeeded = False
                    try:
                        old_fp.close()
                    except OSError:
                        pass
                finally:
                    if rfp is not None:
                        rfp.close()
                    rpath.unlink(missing_ok=True)

            def _commit_session():
                nonlocal new_fp, committed
                if committed or new_fp is None or restored is None:
                    return
                old_fp, self._fp, new_fp = self._fp, new_fp, None
                self.messages[:] = restored
                self.todo_state = []
                self._pending_prompt = None
                self._separate_line = False
                committed = True
                try:
                    old_fp.close()
                except OSError:
                    pass

            try:
                restored = load_session(self.path, stop=boundary)
                self._prepare_rewind_backup(backup, boundary)
                fd, name = tempfile.mkstemp(prefix=".indiecode-rewind-", dir=self.path.parent)
                replacement = Path(name)
                with os.fdopen(fd, "wb") as destination, backup.open("rb") as source:
                    remaining = boundary
                    while remaining:
                        block = source.read(min(remaining, 1024 * 1024))
                        if not block:
                            raise OSError("conversation journal ended before the rewind boundary")
                        destination.write(block)
                        remaining -= len(block)
                    for entry in ({"type": "usage", "totals": self.usage.snapshot()},
                                  {"type": "codemode_store", "store": self.codemode_store}):
                        destination.write((json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
                    destination.flush()
                    os.fsync(destination.fileno())
                new_fp = replacement.open("a", encoding="utf-8")

                def publish(safety_ref):
                    nonlocal published, publish_succeeded
                    record = {"type": "conversation_rewind", "ref": ref, "safety_ref": safety_ref,
                              "conversation_offset": boundary, "backup_session": backup.stem}
                    new_fp.write(json.dumps(record, ensure_ascii=False) + "\n")
                    new_fp.flush()
                    os.fsync(new_fp.fileno())
                    os.replace(replacement, self.path)
                    published = True
                    publish_succeeded = True

                result = git_rewind(ref, cwd=root, publish=publish, rollback=_restore_journal)
                backup_message = f"Pre-rewind conversation saved as session {backup.stem}."
                if result.startswith("ERROR:"):
                    try:
                        _restore_journal()
                    except OSError as restore_err:
                        return (f"{result}\nERROR: restoring pre-rewind conversation journal also failed "
                                f"({restore_err})\n{backup_message}"), False
                    return f"{result}\n{backup_message}", False
                _commit_session()
                return (f"{result}\nRewound conversation to before the selected turn.\n"
                        f"{backup_message}", True)
            except (OSError, ValueError, RuntimeError, RecursionError) as e:
                backup_message = f"\nPre-rewind conversation saved as session {backup.stem}." if backup.exists() else ""
                return f"ERROR: cannot prepare conversation rewind ({e}){backup_message}", False
            except BaseException:
                if not committed and _journal_replaced():
                    if publish_succeeded:
                        _commit_session()
                    else:
                        try:
                            _restore_journal()
                        except OSError:
                            pass
                raise
            finally:
                if new_fp is not None:
                    new_fp.close()
                if replacement is not None:
                    replacement.unlink(missing_ok=True)

    def _prepare_rewind_backup(self, backup: Path, boundary: int):
        ensure_private_directory(backup.parent)
        with self.path.open("rb") as source:
            if boundary:
                source.seek(boundary - 1)
                if source.read(1) != b"\n":
                    raise ValueError("the turn's conversation boundary is damaged")
            entry = json.loads(source.readline().decode("utf-8"))
            if (not isinstance(entry, dict) or entry.get("type") != "message"
                    or not isinstance(entry.get("message"), dict) or entry["message"].get("role") != "user"):
                raise ValueError("the turn's conversation boundary is damaged")
            source.seek(0)
            fd, name = tempfile.mkstemp(prefix=".indiecode-rewind-backup-", dir=backup.parent)
            try:
                with os.fdopen(fd, "wb") as destination:
                    shutil.copyfileobj(source, destination)
                    destination.flush()
                    os.fsync(destination.fileno())
                os.replace(name, backup)
            finally:
                Path(name).unlink(missing_ok=True)

    def close(self):
        with self._write_lock:
            if self._closed:
                return
            try:
                self.sync()
            finally:
                self._closed = True
                try:
                    self._fp.close()
                finally:
                    self._lock.unlink(missing_ok=True)


def load_session(path: Path, *, stop: int | None = None) -> list:
    """Load a session, skipping malformed/truncated JSONL lines and repairing
    interrupted tool calls. A crash-damaged last line must not block resume."""
    from . import core as _core
    messages = [{"role": "system", "content": STATE.SYSTEM_PROMPT or _core.build_system_prompt()}]
    bad = 0
    try:
        for _, entry in _session_records(path, stop):
            if entry is None:
                bad += 1
                continue
            if entry.get("type") == "message" and isinstance(entry.get("message"), dict):
                messages.append(entry["message"])
                continue
            summary = entry.get("summary")
            if entry.get("type") != "compaction" or not isinstance(summary, str) or not summary:
                continue
            kept = entry.get("kept")
            if not isinstance(kept, list):
                replaced = entry.get("replaced")
                kept = (messages[1 + replaced:]
                        if isinstance(replaced, int) and 0 < replaced < len(messages) - 1 else [])
            messages = [messages[0], {"role": "user", "content": "[Context compacted. Summary:]\n" + summary}]
            messages.extend(message for message in kept if isinstance(message, dict))
    except OSError as e:
        raise RuntimeError(f"cannot read session {path}: {e}") from e
    _core.repair_tool_call_pairs(messages)
    from .policy import filter_output
    for message in messages:
        if message.get("role") == "tool" and isinstance(message.get("content"), str):
            message["content"] = filter_output(message["content"])
    if bad:
        _log(f"[session recovery: skipped {bad} malformed line(s) in {path.name}]")
    return messages

def list_sessions() -> list:
    if not STATE.SESSION_DIR.exists():
        return []
    items = []
    try:
        candidates = list(STATE.SESSION_DIR.glob("*.jsonl"))
    except OSError:
        return []
    for p in candidates:
        try:
            mtime = p.stat().st_mtime
        except (FileNotFoundError, OSError):
            continue
        items.append((mtime, p.name, p))
    items.sort()
    return [p for _, _, p in items]

def find_session(ref: str | None) -> Path | None:
    sessions = list_sessions()
    if not sessions:
        return None
    if not ref or ref == "latest":
        return sessions[-1]
    matches = [p for p in sessions if p.name == ref or p.stem == ref
               or p.stem.startswith(ref)]
    if len(matches) > 1:
        raise ValueError(f"ambiguous session id '{ref}': " + ", ".join(p.stem for p in matches[-5:]))
    if not matches:
        raise ValueError(f"unknown session '{ref}' (see /sessions)")
    return matches[0]

def latest_session() -> Path | None:
    return find_session("latest")

def _delete_session_checkpoints(path: Path):
    try:
        for entry in _session_entries(path):
            if entry and entry.get("type") == "header" and isinstance(entry.get("cwd"), str):
                root = git_repo_root(Path(entry["cwd"]))
                if root:
                    for ref in ckpt_refs(path.stem, cwd=root):
                        _git(["update-ref", "-d", ref], root)
                return
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

def gc_state(days: int = 30, current: Path | None = None,
             max_sessions: int = 0, max_bytes: int = 0) -> tuple:
    """Delete old or excess session/spool files. Returns (session_count, spool_count).

    In addition to age (`days`), optional `max_sessions` and `max_bytes` caps
    (also configurable via `INDIECODE_GC_MAX_SESSIONS` / `INDIECODE_GC_MAX_BYTES`)
    evict the oldest unlocked files first while preserving `current`."""
    cutoff = time.time() - max(1, days) * 86400
    current = Path(current) if current is not None else None
    current_lock = _session_lock_path(current) if current is not None else None
    if not max_sessions:
        try:
            max_sessions = int(os.environ.get("INDIECODE_GC_MAX_SESSIONS", "0") or 0)
        except ValueError:
            max_sessions = 0
    if not max_bytes:
        try:
            max_bytes = int(os.environ.get("INDIECODE_GC_MAX_BYTES", "0") or 0)
        except ValueError:
            max_bytes = 0

    def _unlink(directory: Path, p: Path) -> bool:
        try:
            if directory == STATE.SESSION_DIR and p.suffix == ".jsonl":
                _delete_session_checkpoints(p)
            p.unlink()
            if directory == STATE.SESSION_DIR and p.suffix == ".jsonl":
                lock = _session_lock_path(p)
                if lock != current_lock:
                    _unlink_stale_lock(lock)
            return True
        except OSError:
            return False

    counts = []
    for directory in (STATE.SESSION_DIR, STATE.SPOOL_DIR):
        removed = 0
        if directory.exists():
            # Pass 1: age-based pruning (and stale .lock cleanup)
            survivors = []
            for p in directory.iterdir():
                try:
                    if p.name.startswith("."):
                        continue
                    if directory == STATE.SESSION_DIR and p.suffix == ".lock":
                        if p != current_lock and stat.S_ISREG(p.lstat().st_mode):
                            _unlink_stale_lock(p)
                        continue
                    if directory == STATE.SESSION_DIR and p.suffix != ".jsonl":
                        continue
                    st = p.lstat()
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    locked = (p == current) or _session_lock_active(p)
                    if not locked and st.st_mtime < cutoff:
                        if _unlink(directory, p):
                            removed += 1
                        continue
                    survivors.append((st.st_mtime, st.st_size, p, locked))
                except OSError:
                    pass
            # Pass 2: count / byte caps (oldest unlocked evicted first)
            survivors.sort(key=lambda item: (item[0], item[2].name))
            is_sess_dir = (directory == STATE.SESSION_DIR)
            if is_sess_dir and max_sessions > 0:
                sess_items = [it for it in survivors if it[2].suffix == ".jsonl"]
                excess = len(sess_items) - max_sessions
                if excess > 0:
                    evicted = set()
                    for mtime, sz, p, locked in sess_items:
                        if excess <= 0:
                            break
                        if locked:
                            continue
                        if _unlink(directory, p):
                            removed += 1
                            excess -= 1
                            evicted.add(p)
                    if evicted:
                        survivors = [it for it in survivors if it[2] not in evicted]
            if max_bytes > 0:
                total_bytes = sum(it[1] for it in survivors)
                if total_bytes > max_bytes:
                    for mtime, sz, p, locked in survivors:
                        if total_bytes <= max_bytes:
                            break
                        if locked:
                            continue
                        if _unlink(directory, p):
                            removed += 1
                            total_bytes -= sz
        counts.append(removed)
    return tuple(counts)

def cmd_sessions(arg: str, current: "Session") -> str:
    parts = arg.split()
    if parts and parts[0] == "gc":
        try:
            days = int(parts[1]) if len(parts) > 1 else 30
            max_sessions = int(parts[2]) if len(parts) > 2 else 0
            max_mb = int(parts[3]) if len(parts) > 3 else 0
        except ValueError:
            return "usage: /sessions gc [days=30] [max_sessions=0] [max_mb=0]"
        ns, nb = gc_state(days, current.path, max_sessions=max_sessions,
                          max_bytes=max(0, max_mb) * 1024 * 1024)
        extra = []
        if max_sessions > 0:
            extra.append(f"keep<={max_sessions}")
        if max_mb > 0:
            extra.append(f"cap<={max_mb}MB")
        detail = f"older than {max(1, days)}d" + (f", {', '.join(extra)}" if extra else "")
        return f"removed {ns} old session(s) and {nb} old spool file(s) ({detail})"
    if parts and parts[0] == "export":
        raw_path = arg.lstrip()[len("export"):].strip()
        if not raw_path:
            return "usage: /sessions export PATH"
        target = Path(raw_path).expanduser()
        if not target.is_absolute():
            target = STATE.CWD / target
        temp_name = None
        try:
            resolved = target.resolve()
            if resolved == current.path.resolve() or resolved == current._lock.resolve():
                return "ERROR: export destination is in use by the current session"
            current.sync()
            fd, temp_name = tempfile.mkstemp(prefix=".indiecode-export-", dir=target.parent)
            with os.fdopen(fd, "wb") as destination, current.path.open("rb") as source:
                shutil.copyfileobj(source, destination)
                destination.flush()
                os.fsync(destination.fileno())
            os.replace(temp_name, target)
        except OSError as e:
            return f"ERROR: cannot export session: {e}"
        finally:
            if temp_name is not None:
                Path(temp_name).unlink(missing_ok=True)
        return f"exported current session to {target}"
    if parts and parts[0] == "search":
        needle = " ".join(parts[1:]).casefold()
        if not needle:
            return "usage: /sessions search TEXT"
        matches = []
        for p in list_sessions():
            try:
                with p.open(encoding="utf-8", errors="replace") as f:
                    if any(needle in line.casefold() for line in f):
                        matches.append(p.stem)
            except OSError:
                pass
        return "matching sessions:\n" + "\n".join(matches[-20:]) if matches else "no matching sessions"
    sessions = list_sessions()
    if not sessions:
        return "no saved sessions"
    lines = ["sessions (newest last; resume: --resume ID):"]
    for p in sessions[-20:]:
        try:
            st = p.stat()
        except (FileNotFoundError, OSError):
            continue
        marker = " ← current" if p == current.path else ""
        stamp = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        lines.append(f"  {p.stem}  {stamp}  {st.st_size}B{marker}")
    lines.append("switch: /sessions ID · search: /sessions search TEXT · " +
                         "export: /sessions export PATH · gc: /sessions gc [days=30]")
    return "\n".join(lines)



__all__ = [n for n in globals() if not n.startswith("__") and n not in {"json", "os", "shutil", "subprocess", "time", "datetime", "timezone", "Path", "STATE", "BUILTIN_PROVIDERS", "_log"}]
