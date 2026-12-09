"""Git checkpoints and private, resumable JSONL session persistence."""
import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from .providers import UsageStats
from .state import STATE, _log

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

def _git(args: list, cwd, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, **(env_extra or {})}
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, env=env, timeout=30)

def git_repo_root(cwd=None) -> Path | None:
    cwd = cwd or STATE.CWD
    try:
        r = _git(["rev-parse", "--show-toplevel"], cwd)
        if r.returncode == 0 and r.stdout.strip():
            return Path(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return None

def _git_dir(root: Path) -> Path:
    r = _git(["rev-parse", "--absolute-git-dir"], root)
    p = Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else root / ".git"
    return p if p.is_absolute() else (root / p)

def _scratch(gitdir: Path) -> tuple:
    """(env-with-scratch-index, index-path) — pid-suffixed so parallel
    processes on the same repo can't collide."""
    idx = gitdir / f"indiecode-scratch-{os.getpid()}"
    return {"GIT_INDEX_FILE": str(idx)}, idx

def git_checkpoint(stem: str, seq: int, cwd=None) -> str | None:
    """Snapshot the tree; returns the ref name, or None if not a git repo.
    Ref: refs/indiecode/<session-stem>/<unix>-<seq> (sortable chronologically)."""
    cwd = cwd or STATE.CWD
    if not STATE.CHECKPOINTS_ENABLED:
        return None
    if not stem:
        return None
    root = git_repo_root(cwd)
    if root is None:
        return None
    envx, idx = _scratch(_git_dir(root))
    def g(*a):
        return _git(list(a), root, envx)
    ref = f"{CKPT_REF_PREFIX}/{stem}/{int(time.time()):010d}-{seq:04d}"
    try:
        head = g("rev-parse", "--verify", "HEAD").stdout.strip()
        seeded = g("read-tree", head) if head else g("read-tree", "--empty")
        if seeded.returncode != 0 or g("add", "-A", "--", ":/").returncode != 0:
            return None
        tree = g("write-tree").stdout.strip()
        commit_args = [tree, "-m", f"indiecode checkpoint {seq}"]
        if head:
            commit_args += ["-p", head]
        commit = g("commit-tree", *commit_args).stdout.strip()
        if not commit or g("update-ref", ref, commit).returncode != 0:
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        idx.unlink(missing_ok=True)
    _ckpt_retire_old(root, stem)
    return ref

def ckpt_refs(stem: str, cwd=None) -> list:
    """Sorted (oldest first) checkpoint refs for a session stem."""
    cwd = cwd or STATE.CWD
    root = git_repo_root(cwd)
    if root is None or not stem:
        return []
    r = _git(["for-each-ref", "--format=%(refname)",
              f"{CKPT_REF_PREFIX}/{stem}/"], root)
    return sorted(l for l in r.stdout.splitlines() if l.strip()) if r.returncode == 0 else []

def _ckpt_retire_old(root: Path, stem: str):
    refs = ckpt_refs(stem, cwd=root)
    for old in refs[:-CKPT_KEEP] if len(refs) > CKPT_KEEP else []:
        _git(["update-ref", "-d", old], root)

def _git_file_set(root: Path) -> set:
    """Current on-disk file set (gitignore-aware) via the scratch index."""
    envx, idx = _scratch(_git_dir(root))
    try:
        head = _git(["rev-parse", "--verify", "HEAD"], root, envx).stdout.strip()
        seeded = (_git(["read-tree", head], root, envx) if head else
                  _git(["read-tree", "--empty"], root, envx))
        if (seeded.returncode == 0
                and _git(["add", "-A", "--", ":/"], root, envx).returncode == 0):
            r = _git(["ls-files", "-z"], root, envx)
            if r.returncode == 0:
                return {p for p in r.stdout.split("\0") if p}
    finally:
        idx.unlink(missing_ok=True)
    return set()

def git_rewind(ref: str, cwd=None, hard: bool = False) -> str:
    """Restore working-tree files from a checkpoint ref (scratch index +
    checkout-index; the user's index/HEAD stay untouched). Files created after
    the checkpoint are kept and reported. Takes a pre-rewind safety checkpoint
    first, so a rewind is itself rewindable."""
    cwd = cwd or STATE.CWD
    root = git_repo_root(cwd)
    if root is None:
        return "ERROR: not a git repository — checkpoints unavailable"
    before = _git_file_set(root)
    stem = ref[len(CKPT_REF_PREFIX) + 1:].partition("/")[0]
    pre = git_checkpoint(f"{stem}", 9999, cwd=root)  # safety snapshot (retired like any other)
    if hard and not pre:
        return "ERROR: hard rewind requires a pre-rewind safety checkpoint"
    envx, idx = _scratch(_git_dir(root))
    try:
        if (_git(["read-tree", ref], root, envx).returncode != 0
                or _git(["checkout-index", "-a", "-f"], root, envx).returncode != 0):
            return f"ERROR: rewind failed (bad ref {ref}?)"
    finally:
        idx.unlink(missing_ok=True)
    snap = _git(["ls-tree", "-r", "--name-only", "-z", ref], root)
    snap_files = {p for p in snap.stdout.split("\0") if p} if snap.returncode == 0 else set()
    extras = sorted(before - snap_files)
    if hard and extras:
        for rel in extras:
            target = (root / rel).resolve()
            try:
                target.relative_to(root.resolve())
                if target.is_file() or target.is_symlink():
                    target.unlink()
            except (OSError, ValueError):
                pass
        extras = []
        msg = [f"rewound working tree to {ref} (hard: post-checkpoint files deleted)"]
    else:
        msg = [f"rewound working tree to {ref}"]
    if pre:
        msg.append(f"(pre-rewind state saved as {pre})")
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
        return _pid_alive(int(lock.read_text().strip()))
    except (OSError, ValueError):
        return False

def read_session_usage(path: Path) -> UsageStats:
    usage = UsageStats()
    try:
        for line in path.read_text(errors="replace").splitlines():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("type") == "usage" and isinstance(entry.get("totals"), dict):
                t = entry["totals"]
                usage.prompt_tokens = int(t.get("prompt_tokens") or 0)
                usage.completion_tokens = int(t.get("completion_tokens") or 0)
                usage.total_tokens = int(t.get("total_tokens") or 0)
                usage.requests = int(t.get("requests") or 0)
                if t.get("cost_usd") is not None:
                    usage.cost_usd = float(t["cost_usd"])
                    usage.cost_known = True
    except OSError:
        pass
    return usage

def read_session_codemode_store(path: Path) -> dict:
    store = {}
    try:
        for line in path.read_text(errors="replace").splitlines():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("type") == "codemode_store" and isinstance(entry.get("store"), dict):
                store = dict(entry["store"])
    except OSError:
        pass
    return store

class Session:
    def __init__(self, path: Path | None = None, messages: list | None = None):
        self.path = path or self._new_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._closed = False
        self._lock = _session_lock_path(self.path)
        try:
            fd_lock = os.open(self._lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if _session_lock_active(self.path):
                raise RuntimeError(f"session is active in another process: {self.path}")
            self._lock.unlink(missing_ok=True)
            fd_lock = os.open(self._lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd_lock, "w") as f:
            f.write(str(os.getpid()))
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            self._fp = os.fdopen(fd, "a")
        except BaseException:
            self._lock.unlink(missing_ok=True)
            raise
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
        STATE.SESSION_DIR.mkdir(parents=True, exist_ok=True)
        return STATE.SESSION_DIR / f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}_{os.getpid()}.jsonl"

    def _write(self, entry: dict):
        self._fp.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._fp.flush()

    def sync(self):
        if not self._closed:
            self._fp.flush()
            try:
                os.fsync(self._fp.fileno())
            except OSError:
                pass

    def append(self, entry: dict):
        self._write(entry)

    def close(self):
        if self._closed:
            return
        self.sync()
        self._closed = True
        try:
            self._fp.close()
        finally:
            self._lock.unlink(missing_ok=True)


def load_session(path: Path) -> list:
    """Load a session, skipping malformed/truncated JSONL lines and repairing
    interrupted tool calls. A crash-damaged last line must not block resume."""
    from . import core as _core
    messages = [{"role": "system", "content": STATE.SYSTEM_PROMPT or _core.build_system_prompt()}]
    bad = 0
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError as e:
        raise RuntimeError(f"cannot read session {path}: {e}") from e
    for line in lines:
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            bad += 1
            continue
        if entry.get("type") == "message" and isinstance(entry.get("message"), dict):
            messages.append(entry["message"])
        elif entry.get("type") == "compaction" and entry.get("summary"):
            if isinstance(entry.get("kept"), list):
                kept = entry["kept"]
            else:
                replaced = entry.get("replaced")
                kept = (messages[1 + replaced:]
                        if isinstance(replaced, int) and replaced > 0
                        and 1 + replaced < len(messages) else [])
            # Mirror maybe_compact(): system + summary-user + kept tail, with no
            # fake assistant ack (keeps replay identical to the live compacted context).
            messages = [messages[0],
                        {"role": "user", "content": "[Context compacted. Summary:]\n" + entry["summary"]}] + kept
    _core.repair_tool_call_pairs(messages)
    if bad:
        _log(f"[session recovery: skipped {bad} malformed line(s) in {path.name}]")
    return messages

def list_sessions() -> list:
    if not STATE.SESSION_DIR.exists():
        return []
    return sorted(STATE.SESSION_DIR.glob("*.jsonl"),
                  key=lambda p: (p.stat().st_mtime, p.name))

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
        for line in path.read_text(errors="replace").splitlines():
            entry = json.loads(line)
            if entry.get("type") == "header" and entry.get("cwd"):
                root = git_repo_root(Path(entry["cwd"]))
                if root:
                    for ref in ckpt_refs(path.stem, cwd=root):
                        _git(["update-ref", "-d", ref], root)
                return
    except (OSError, ValueError, json.JSONDecodeError):
        pass

def gc_state(days: int = 30, current: Path | None = None,
             max_sessions: int = 0, max_bytes: int = 0) -> tuple:
    """Delete old or excess session/spool files. Returns (session_count, spool_count).

    In addition to age (`days`), optional `max_sessions` and `max_bytes` caps
    (also configurable via `INDIECODE_GC_MAX_SESSIONS` / `INDIECODE_GC_MAX_BYTES`)
    evict the oldest unlocked files first while preserving `current`."""
    cutoff = time.time() - max(1, days) * 86400
    current = Path(current) if current is not None else None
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
            return True
        except OSError:
            return False

    counts = []
    for directory in (STATE.SESSION_DIR, STATE.SPOOL_DIR):
        removed = 0
        if directory.exists():
            # Pass 1: age-based pruning
            survivors = []
            for p in directory.iterdir():
                try:
                    if not p.is_file():
                        continue
                    st = p.stat()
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
        if len(parts) != 2:
            return "usage: /sessions export PATH"
        target = Path(parts[1]).expanduser()
        current._fp.flush()
        os.fsync(current._fp.fileno())
        shutil.copyfile(current.path, target)
        os.chmod(target, 0o600)
        return f"exported current session to {target}"
    if parts and parts[0] == "search":
        needle = " ".join(parts[1:]).casefold()
        if not needle:
            return "usage: /sessions search TEXT"
        matches = []
        for p in list_sessions():
            try:
                if needle in p.read_text(errors="replace").casefold():
                    matches.append(p.stem)
            except OSError:
                pass
        return "matching sessions:\n" + "\n".join(matches[-20:]) if matches else "no matching sessions"
    sessions = list_sessions()
    if not sessions:
        return "no saved sessions"
    lines = ["sessions (newest last; resume: --resume ID):"]
    for p in sessions[-20:]:
        marker = " ← current" if p == current.path else ""
        stamp = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        lines.append(f"  {p.stem}  {stamp}  {p.stat().st_size}B{marker}")
    lines.append("switch: /sessions ID · search: /sessions search TEXT · " +
                         "export: /sessions export PATH · gc: /sessions gc [days=30]")
    return "\n".join(lines)



__all__ = [n for n in globals() if not n.startswith("__") and n not in {"json", "os", "shutil", "subprocess", "time", "datetime", "timezone", "Path", "STATE", "_log"}]
