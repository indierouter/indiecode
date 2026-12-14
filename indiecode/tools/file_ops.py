"""File, edit, bash/background-job, and search tools.

Runtime configuration is injected as callbacks so tests and hot reloads can
change the active cwd/provider/security state without stale captures.
"""
import ast
import codecs
import difflib
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from .common import ensure_private_directory, file_lock
from ..execution_context import _tool_context
from ..state import BUILTIN_PROVIDERS, STATE, _emit

MAX_LINES = 2000
MAX_BYTES = 50 * 1024
BASH_TIMEOUT = 120
SPOOL_MAX_BYTES = 64 * 1024 * 1024
OUTPUT_QUEUE_LIMIT = 200

def truncate_lines(content: str, max_lines: int = MAX_LINES, max_bytes: int = MAX_BYTES):
    """Truncate on line boundaries. Returns (text, truncated, note)."""
    lines = content.split("\n")
    if content.endswith("\n"):
        lines.pop()
    total_lines, total_bytes = len(lines), len(content.encode("utf-8", "replace"))
    if total_lines <= max_lines and total_bytes <= max_bytes:
        return content, False, ""
    out, nbytes = [], 0
    for line in lines[:max_lines]:
        lb = len(line.encode("utf-8", "replace")) + 1
        if nbytes + lb > max_bytes:
            break
        out.append(line)
        nbytes += lb
    note = (f"[truncated: kept {len(out)}/{total_lines} lines, "
            f"{nbytes}/{total_bytes} bytes]")
    return "\n".join(out), True, note

def truncate_tail(content: str, max_lines: int = MAX_LINES, max_bytes: int = MAX_BYTES):
    """Keep the TAIL of content (errors come last). Returns (text, truncated, note)."""
    lines = content.split("\n")
    if content.endswith("\n"):
        lines.pop()
    total_lines, total_bytes = len(lines), len(content.encode("utf-8", "replace"))
    if total_lines <= max_lines and total_bytes <= max_bytes:
        return content, False, ""
    out, nbytes = [], 0
    for line in reversed(lines[-max_lines:]):
        encoded = line.encode("utf-8", "replace")
        lb = len(encoded) + (1 if out else 0)
        if nbytes + lb > max_bytes:
            if not out and max_bytes > 0:
                snippet = encoded[-max_bytes:].decode("utf-8", "ignore")
                out.append(snippet)
                nbytes = len(snippet.encode("utf-8"))
            break
        out.append(line)
        nbytes += lb
    out.reverse()
    note = (f"[truncated: kept last {len(out)}/{total_lines} lines, "
            f"{nbytes}/{total_bytes} bytes]")
    return "\n".join(out), True, note

def spool_output(content: str, tag: str) -> str:
    """Write output to a private spool, returning its path on success."""
    path = None
    try:
        ensure_private_directory(STATE.SPOOL_DIR)
        tag = re.sub(r"[^a-zA-Z0-9_-]", "-", tag)[:64]
        fd, path = tempfile.mkstemp(prefix=f"{tag}-", suffix=".txt", dir=STATE.SPOOL_DIR)
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as out:
            out.write(content)
        return path
    except OSError:
        if path is not None:
            Path(path).unlink(missing_ok=True)
        return ""

def _resolve(path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else (STATE.CWD / p)

def _record_file_hash(p: Path, target: Path, digest: str):
    runtime = _tool_context().get("runtime")
    if runtime is None:
        return
    runtime.local_state.setdefault("file_paths", {})[str(p.absolute())] = str(target)
    runtime.local_state.setdefault("file_hashes", {})[str(target)] = digest

def _check_stale_file(p: Path, target: Path, digest: str | None):
    runtime = _tool_context().get("runtime")
    if runtime is None:
        return None
    previous_target = runtime.local_state.get("file_paths", {}).get(str(p.absolute()))
    expected = runtime.local_state.get("file_hashes", {}).get(str(target))
    if (previous_target is not None and previous_target != str(target)
            or expected is not None and expected != digest):
        raise _stale_file(p)

def _stale_file(p: Path) -> OSError:
    return OSError(f"stale file: {p} changed on disk; re-read it before writing or editing")

def _file_version(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)

def _validate_file(p: Path, target: Path, info: os.stat_result | None):
    try:
        current = _file_version(target.lstat())
    except FileNotFoundError:
        current = None
    if p.resolve() != target or current != (_file_version(info) if info else None):
        raise _stale_file(p)

def _open_regular(path: Path):
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"not a regular file: {path}")
        return os.fdopen(fd, "rb"), info
    except BaseException:
        os.close(fd)
        raise

_OUTLINE_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?(?:def|class|function|interface|type|struct|enum|trait|impl|fn)\s+[A-Za-z_][\w]*")
_LINE_ENDING = re.compile(r"\r\n|[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]")
_MAX_AST_BYTES = 1024 * 1024

def _extract_outline(p: Path, text: str) -> str:
    """Compact symbol outline (classes/functions with line numbers) for fast large-file navigation."""
    lines = text.splitlines()
    out = []
    if p.suffix.lower() == ".py":
        try:
            tree = ast.parse(text, str(p))
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    end = getattr(node, "end_lineno", node.lineno)
                    out.append(f"{node.lineno:>6}-{end:<6}| def {node.name}(...)")
                elif isinstance(node, ast.ClassDef):
                    end = getattr(node, "end_lineno", node.lineno)
                    out.append(f"{node.lineno:>6}-{end:<6}| class {node.name}")
                    for sub in node.body:
                        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            send = getattr(sub, "end_lineno", sub.lineno)
                            out.append(f"{sub.lineno:>6}-{send:<6}|   def {sub.name}(...)")
        except (SyntaxError, RecursionError):
            pass
    if not out:
        out = [f"{idx:>6}| {ln[:140]}" for idx, ln in enumerate(lines, 1)
               if _OUTLINE_RE.match(ln)]
    if not out:
        return f"[outline: {p} — no top-level symbols detected in {len(lines)} lines]"
    body, truncated, note = truncate_lines("\n".join(out))
    return body + f"\n[outline: {p} — {len(lines)} lines total]" + (f" {note}" if truncated else "")

def _bounded_text_lines(stream, digest):
    """Split decoded lines while hashing the original bytes, retaining only line prefixes."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    prefix, pending_cr = "", ""
    clipped = False
    while True:
        data = stream.read(64 * 1024)
        digest.update(data)
        text = pending_cr + decoder.decode(data, final=not data)
        pending_cr = ""
        if data and text.endswith("\r"):
            text, pending_cr = text[:-1], "\r"
        start = 0
        for ending in _LINE_ENDING.finditer(text):
            line = prefix + text[start:ending.start()]
            yield line[:MAX_BYTES], clipped or len(line) > MAX_BYTES
            prefix, clipped = "", False
            start = ending.end()
        if not clipped:
            prefix += text[start:]
            clipped = len(prefix) > MAX_BYTES
            prefix = prefix[:MAX_BYTES]
        if not data:
            if prefix or clipped:
                yield prefix, clipped
            return

def tool_read(path: str, offset: int = 1, limit: int = MAX_LINES, outline: bool = False) -> str:
    p = _resolve(path)
    start = max(1, offset)
    limit = max(0, min(limit, MAX_LINES))
    digest = hashlib.sha256()
    try:
        target = p.resolve()
        stream, info = _open_regular(target)
        with stream:
            if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
                return f"[image file: {p} ({info.st_size} bytes) — attach with @{path} in a user prompt to view]"
            if b"\x00" in stream.peek(8192)[:8192]:
                return f"ERROR: binary file: {p} ({info.st_size} bytes) — cannot display as text"
            if outline and info.st_size <= _MAX_AST_BYTES:
                data = stream.read(_MAX_AST_BYTES + 1)
                _validate_file(p, target, info)
                _record_file_hash(p, target, hashlib.sha256(data).hexdigest())
                return _extract_outline(p, data.decode("utf-8", "replace"))
            total, size = 0, 0
            rows = []
            truncated = False
            for total, (line, clipped) in enumerate(_bounded_text_lines(stream, digest), 1):
                if outline:
                    if not _OUTLINE_RE.match(line):
                        continue
                    line = line[:140]
                    clipped = False
                elif not start <= total < start + limit:
                    continue
                if truncated:
                    continue
                label = f"{total:>6}| "
                data = line.encode("utf-8")
                room = MAX_BYTES - size - len(label) - 1
                if clipped or len(rows) == MAX_LINES or len(data) > room:
                    truncated = True
                    if not rows:
                        rows.append(label + data[:room - 3].decode("utf-8", "ignore") + "...")
                    continue
                rows.append(label + line)
                size += len(label) + len(data) + 1
            _validate_file(p, target, info)
    except FileNotFoundError:
        return f"ERROR: no such file: {p}"
    except (OSError, RuntimeError, ValueError) as e:
        return f"ERROR: {e}"
    _record_file_hash(p, target, digest.hexdigest())
    if outline:
        if not rows:
            return f"[outline: {p} — no top-level symbols detected in {total} lines]"
        footer = f"[outline: {p} — {total} lines total]"
    else:
        shown = f"{start}..{start + len(rows) - 1}" if rows else "none"
        footer = f"[file: {p} — {total} lines total, showing {shown}]"
    if truncated:
        footer += " [truncated: output limit reached]"
    return "\n".join([*rows, footer])

DIFF_CONTEXT = 2      # context lines around each edit in diff previews
DIFF_MAX_LINES = 50   # cap: previews are for verification, not fidelity
DIFF_MAX_INPUT = 256 * 1024

def _diff_preview(before: str, after: str, path_label: str) -> str:
    """Compact unified diff of a file change (stdlib difflib — no git needed,
    works on the in-memory strings the tool already holds). Capped so huge
    edits don't burn context; the model can `read` if it needs full fidelity."""
    if before == after:
        return ""
    if len(before) + len(after) > DIFF_MAX_INPUT:
        return "[diff omitted: file exceeds preview size limit]"
    diff = list(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=path_label, tofile=path_label, n=DIFF_CONTEXT))
    if not diff:
        return ""
    body = "".join(diff)
    nlines = len(diff)
    if nlines > DIFF_MAX_LINES:
        body = "".join(diff[:DIFF_MAX_LINES])
        body += f"… ({nlines - DIFF_MAX_LINES} more diff lines; `read` {path_label} for full content)\n"
    body, truncated, note = truncate_lines(body, max_bytes=MAX_BYTES)
    return body.rstrip("\n") + (f"\n{note}" if truncated else "")

def confirmation_preview(name: str, args: dict) -> str:
    """Preview a proposed write/edit BEFORE approval, without mutating files.
    Exact edit matches are previewed; fuzzy/ambiguous matches are left to the
    tool's normal validation rather than guessing in a security prompt."""
    if name not in ("write", "edit"):
        return ""
    p = _resolve(str(args.get("path", "")))
    try:
        target = p.resolve()
        if target.is_file():
            stream, _ = _open_regular(target)
            with stream:
                raw = stream.read(DIFF_MAX_INPUT + 1)
            if len(raw) > DIFF_MAX_INPUT:
                return "[diff omitted: file exceeds preview size limit]"
            before = raw.decode("utf-8", "replace")
        else:
            before = ""
    except (OSError, RuntimeError, ValueError):
        return ""
    if name == "write":
        after = str(args.get("content", ""))
    else:
        edits = args.get("edits")
        if isinstance(edits, str):
            try:
                edits = json.loads(edits)
            except json.JSONDecodeError:
                edits = None
        if isinstance(edits, dict):
            edits = [edits]
        if not edits and args.get("old_text") is not None:
            edits = [{"oldText": args.get("old_text", ""),
                      "newText": args.get("new_text", "")}]
        if not isinstance(edits, list):
            return ""
        after = before
        for edit in edits:
            if not isinstance(edit, dict):
                return ""
            old = edit.get("oldText", edit.get("old_text"))
            new = edit.get("newText", edit.get("new_text", ""))
            if not isinstance(old, str) or not old or after.count(old) != 1:
                return "(exact diff unavailable: fuzzy or ambiguous edit)"
            after = after.replace(old, str(new), 1)
    return _diff_preview(before, after, str(p))

def _syntax_check(p: Path, text: str) -> str:
    """Fast in-process syntax check for Python files (zero subprocesses)."""
    if p.suffix.lower() != ".py":
        return ""
    if len(text) > _MAX_AST_BYTES:
        return "\n[syntax check skipped: file exceeds size limit]"
    try:
        compile(text, str(p), "exec")
        return ""
    except SyntaxError as e:
        loc = f"line {e.lineno}" + (f", col {e.offset}" if e.offset else "")
        return f"\n[syntax warning ({p.name} {loc}): {e.msg}]"
    except RecursionError:
        return f"\n[syntax warning ({p.name}): Python parser recursion limit exceeded]"

def _edit_snapshot(p: Path, target: Path, *, preview_only: bool = False):
    try:
        stream, info = _open_regular(target)
    except FileNotFoundError:
        _validate_file(p, target, None)
        _check_stale_file(p, target, None)
        return None, None, None
    with stream:
        data = stream.read(DIFF_MAX_INPUT + 1) if preview_only else stream.read()
        digest = hashlib.sha256(data)
        for chunk in iter(lambda: stream.read(64 * 1024), b""):
            digest.update(chunk)
    actual = digest.hexdigest()
    _validate_file(p, target, info)
    _check_stale_file(p, target, actual)
    return info, data, actual

def _copy_edit_metadata(target: Path, staged: Path, staged_fd: int, info: os.stat_result):
    new_info = os.fstat(staged_fd)
    if hasattr(os, "fchown") and (info.st_uid, info.st_gid) != (new_info.st_uid, new_info.st_gid):
        try:
            os.fchown(staged_fd, info.st_uid, info.st_gid)
        except PermissionError:
            if info.st_gid != new_info.st_gid:
                try:
                    os.fchown(staged_fd, -1, info.st_gid)
                except PermissionError:
                    pass
    os.chmod(staged, stat.S_IMODE(info.st_mode))
    if hasattr(os, "listxattr"):
        try:
            xattrs = os.listxattr(target, follow_symlinks=False)
        except OSError:
            xattrs = ()
        for name in xattrs:
            is_user = name.startswith("user.") if isinstance(name, str) else name.startswith(b"user.")
            if not is_user:
                continue
            try:
                value = os.getxattr(target, name, follow_symlinks=False)
                os.setxattr(staged, name, value, follow_symlinks=False)
            except OSError:
                continue

def _replace_file(p: Path, target: Path, info: os.stat_result | None, data: bytes):
    """Stage in a private directory on the same filesystem and recheck before replacing."""
    if info is not None and not os.access(target, os.W_OK):
        raise PermissionError(f"file is not writable: {p}")
    with tempfile.TemporaryDirectory(prefix=".indiecode-write-", dir=target.parent) as staging:
        staged = Path(staging) / "file"
        with staged.open("xb") as out:
            out.write(data)
            out.flush()
            if info is not None:
                _copy_edit_metadata(target, staged, out.fileno(), info)
            os.fsync(out.fileno())
        _validate_file(p, target, info)
        os.replace(staged, target)

def tool_write(path: str, content: str) -> str:
    if not isinstance(content, str):
        return "ERROR: content must be a string"
    p = _resolve(path)
    try:
        target = p.resolve()
        data = content.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        with file_lock(target):
            info, before, previous_digest = _edit_snapshot(p, target, preview_only=True)
            if digest != previous_digest:
                target.parent.mkdir(parents=True, exist_ok=True)
                _replace_file(p, target, info, data)
            _record_file_hash(p, target, digest)
    except (OSError, RuntimeError, ValueError) as e:
        return f"ERROR: {e}"
    warn = _syntax_check(p, content)
    if before is None:
        return f"wrote {len(content)} chars to {p} (new file){warn}"
    if previous_digest == digest:
        return f"overwrote {p} ({len(content)} chars) (content unchanged){warn}"
    if len(before) > DIFF_MAX_INPUT:
        preview = "[diff omitted: file exceeds preview size limit]"
    else:
        preview = _diff_preview(before.decode("utf-8", "replace"), content, str(p))
    note = f"\n{preview}" if preview else " (content unchanged)"
    return f"overwrote {p} ({len(content)} chars){note}{warn}"

def normalize_for_fuzzy(text: str) -> str:
    """Normalize text for fuzzy matching (pi-style progressive transformations):
    NFKC, strip trailing whitespace per line, smart quotes/dashes/special spaces -> ASCII."""
    text = unicodedata.normalize("NFKC", text)
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    text = re.sub(r"[\u2018\u2019\u201A\u201B]", "'", text)
    text = re.sub(r"[\u201C\u201D\u201E\u201F]", '"', text)
    text = re.sub(r"[\u2010\u2011\u2012\u2013\u2014\u2015\u2212]", "-", text)
    text = re.sub(r"[\u00A0\u2002-\u200A\u202F\u205F\u3000]", " ", text)
    return text

def _normalize_line_with_map(line: str):
    """Normalize one line for fuzzy matching; return (norm_line, map) where
    map[i] is the index in the ORIGINAL line of normalized char i.
    Mirrors pi's normalizeForFuzzyMatch: NFKC, strip trailing whitespace,
    smart quotes/dashes/special spaces -> ASCII."""
    chars, maps = [], []
    for i, ch in enumerate(line):
        nf = unicodedata.normalize("NFKC", ch)
        chars.append(nf)
        maps.extend([i] * len(nf))
    s = "".join(chars)
    end = len(s)
    while end > 0 and s[end - 1].isspace():
        end -= 1
    s, maps = s[:end], maps[:end]
    def sub(ch):
        if ch in "\u2018\u2019\u201A\u201B": return "'"
        if ch in "\u201C\u201D\u201E\u201F": return '"'
        if ch in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212": return "-"
        if ch in "\u00A0\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200A\u202F\u205F\u3000": return " "
        return ch
    return "".join(sub(c) for c in s), maps  # substitutions are 1:1, map stays valid

def _split_lines_with_endings(content: str):
    return re.findall(r"[^\n]*\n|[^\n]+", content)

def _fuzzy_replace(text: str, old: str, new: str):
    """pi-style fuzzy replacement: find normalize(old) in normalize(text),
    map the matched normalized range back to original character offsets, and
    preserve unmatched parts and line endings (including CRLF). Returns
    (new_text, None) or (None, reason)."""
    norm_old = normalize_for_fuzzy(old)
    if not norm_old:
        return None, "empty oldText"
    orig_lines = _split_lines_with_endings(text)
    if not orig_lines:
        return None, "not found"
    norm_parts = []
    orig_spans = []  # (orig_start, orig_end, line_idx) for each char in norm_text
    endings = []
    pos = 0
    for line_idx, orig_line in enumerate(orig_lines):
        lc = re.sub(r"(\r\n|\r|\n)$", "", orig_line)
        ending = orig_line[len(lc):]
        endings.append(ending)
        nc, char_map = _normalize_line_with_map(lc)
        norm_parts.append(nc)
        for orig_col in char_map:
            orig_spans.append((pos + orig_col, pos + orig_col + 1, line_idx))
        if ending:
            norm_parts.append("\n")
            orig_spans.append((pos + len(lc), pos + len(orig_line), line_idx))
        pos += len(orig_line)
    norm_text = "".join(norm_parts)
    idx = norm_text.find(norm_old)
    if idx == -1:
        return None, "not found"
    if norm_text.find(norm_old, idx + 1) != -1:
        return None, "ambiguous"
    end = idx + len(norm_old)
    orig_start, _, start_line = orig_spans[idx]
    _, orig_end, _ = orig_spans[end - 1]
    ending = endings[start_line] or next((e for e in endings if e), "\n")
    normalized_new = new.replace("\r\n", "\n").replace("\r", "\n")
    replacement = ending.join(normalized_new.split("\n"))
    return text[:orig_start] + replacement + text[orig_end:], None

def _closest_match_hint(text: str, needle: str) -> str:
    """Find the closest matching window in `text` to save a read round-trip on failed edits."""
    if len(text) + len(needle) > DIFF_MAX_INPUT:
        return ""
    file_lines = text.splitlines()
    needle_lines = [l for l in needle.splitlines() if l.strip()]
    if not file_lines or not needle_lines or len(file_lines) > 4000:
        return ""
    first_norm = needle_lines[0].strip().lower()
    win = max(1, min(len(needle.splitlines()), 12))
    best_score, best_start = 0.0, -1
    target_norm = "\n".join(l.strip() for l in needle.splitlines()[:win])
    step = 1 if len(file_lines) <= 800 else 2
    for idx in range(0, max(1, len(file_lines) - win + 1), step):
        # Quick pre-filter on large files
        chunk = file_lines[idx:idx + win]
        if len(file_lines) > 400 and first_norm[:12] and not any(first_norm[:12] in c.lower() for c in chunk):
            continue
        cand = "\n".join(c.strip() for c in chunk)
        score = difflib.SequenceMatcher(None, target_norm, cand).quick_ratio()
        if score > best_score:
            best_score, best_start = score, idx
    if best_score < 0.52 or best_start < 0:
        return ""
    s = max(0, best_start - 1)
    e = min(len(file_lines), best_start + win + 1)
    snippet = "\n".join(f"{ln_no:>6}| {file_lines[ln_no - 1]}" for ln_no in range(s + 1, e + 1))
    return f"\nClosest match in file (lines {s + 1}..{e}):\n{snippet}"

def tool_edit(path: str, edits=None, old_text=None, new_text=None) -> str:
    """Batched edits: exact match first, fuzzy fallback (pi-style).
    Accepts edits=[{oldText,newText},...] or legacy old_text/new_text.
    Edits are applied sequentially against the evolving content."""
    p = _resolve(path)
    # tolerate models sending edits as a JSON string or a single object
    if isinstance(edits, str):
        try:
            edits = json.loads(edits)
        except json.JSONDecodeError:
            edits = None
    if isinstance(edits, dict):
        edits = [edits]
    if not edits:
        if isinstance(old_text, str) and isinstance(new_text, str):
            edits = [{"oldText": old_text, "newText": new_text}]
        else:
            return "ERROR: provide edits=[{oldText,newText},...] or old_text/new_text"
    if not isinstance(edits, list):
        return "ERROR: edits must be a list of objects"
    try:
        target = p.resolve()
        with file_lock(target):
            info, raw, digest = _edit_snapshot(p, target)
            if raw is None:
                return f"ERROR: no such file: {p}"
            if b"\x00" in raw:
                return f"ERROR: cannot edit binary file: {p}"
            before = raw.decode("utf-8")
            text, n_fuzzy = _apply_text_edits(before, edits)
            if text != before:
                data = text.encode("utf-8")
                _replace_file(p, target, info, data)
                digest = hashlib.sha256(data).hexdigest()
            _record_file_hash(p, target, digest)
    except (OSError, RuntimeError, ValueError) as e:
        return f"ERROR: {e}"
    suffix = f" ({n_fuzzy} via fuzzy match)" if n_fuzzy else ""
    preview = _diff_preview(before, text, str(p))
    note = f"\n{preview}" if preview else ""
    warn = _syntax_check(p, text)
    return (f"edited {p} ({len(edits)} replacement{'s' if len(edits) > 1 else ''})"
            f"{suffix}{note}{warn}")

def _apply_text_edits(text: str, edits: list) -> tuple[str, int]:
    n_fuzzy = 0
    for i, edit in enumerate(edits):
        if not isinstance(edit, dict):
            raise ValueError(f"edits[{i}] is not an object")
        old = edit.get("oldText", edit.get("old_text"))
        new = edit.get("newText", edit.get("new_text"))
        if not isinstance(old, str) or not isinstance(new, str):
            raise ValueError(f"edits[{i}] missing oldText/newText")
        if not old:
            raise ValueError(f"edits[{i}].oldText must be non-empty")
        n = text.count(old)
        if n == 1:
            text = text.replace(old, new, 1)
            continue
        if n > 1:
            raise ValueError(f"edits[{i}].oldText matches {n} locations; make it more specific")
        candidate, reason = _fuzzy_replace(text, old, new)
        if candidate is None:
            if reason == "ambiguous":
                raise ValueError(f"edits[{i}].oldText matches multiple locations (fuzzy); make it more specific")
            hint = _closest_match_hint(text, old)
            raise ValueError(f"edits[{i}].oldText not found in file (exact or fuzzy){hint}")
        text = candidate
        n_fuzzy += 1
    return text, n_fuzzy

def _kill_process_tree(proc: subprocess.Popen):
    """Terminate a shell and its children; escalate to SIGKILL if needed."""
    if proc.returncode is not None:
        return
    if os.name == "posix":
        # Signal the process group BEFORE reaping proc so proc.pid cannot be
        # reused by the OS while we signal it.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.terminate()
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            proc.wait(timeout=0.5)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        return
    try:
        proc.terminate()
        proc.wait(timeout=0.5)
        return
    except subprocess.TimeoutExpired:
        pass
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=0.5)
    except (ProcessLookupError, PermissionError, OSError, subprocess.TimeoutExpired):
        pass

def _sanitized_bash_env() -> dict:
    """Build subprocess env for tool_bash. Strips configured provider API key
    env vars by default so untrusted scripts cannot exfiltrate them."""
    env = dict(os.environ)
    env.pop("INDIECODE_SERVER_API_KEY", None)
    env.pop("INDIECODE_WORKER_PROMPT", None)
    if STATE.BASH_INHERIT_API_KEYS:
        return env
    strip_vars = {"INDIECODE_API_KEY", "HARNESS_API_KEY"}
    for cfg in BUILTIN_PROVIDERS.values():
        if cfg.get("api_key_env"):
            strip_vars.add(cfg["api_key_env"])
    for cfg in STATE.PROVIDERS.values():
        if cfg.get("api_key_env"):
            strip_vars.add(cfg["api_key_env"])
    for k in strip_vars:
        env.pop(k, None)
    return env

def _start_shell(command: str, **kwargs):
    executable = (shutil.which("bash") or shutil.which("sh")) if os.name == "posix" else None
    return subprocess.Popen(command, shell=True, executable=executable,
                            cwd=STATE.CWD, env=_sanitized_bash_env(), stdin=subprocess.DEVNULL,
                            stderr=subprocess.STDOUT, start_new_session=(os.name == "posix"), **kwargs)

_BG_JOBS: dict = {}
_BG_JOBS_LOCK = threading.Lock()
_BG_JOB_SEQ = 0

def _cleanup_bg_jobs():
    with _BG_JOBS_LOCK:
        jobs = list(_BG_JOBS.values())
    for job in jobs:
        proc = job.get("proc")
        if proc is not None and proc.returncode is None:
            _kill_process_tree(proc)
        job["reader"].join(timeout=0.1)

def _start_bg_job(command: str) -> str:
    global _BG_JOB_SEQ
    with _BG_JOBS_LOCK:
        _BG_JOB_SEQ += 1
        jid = f"bg-{_BG_JOB_SEQ}"
    spool_path = None
    fp = None
    try:
        ensure_private_directory(STATE.SPOOL_DIR)
        fd, name = tempfile.mkstemp(prefix=f"{jid}-", suffix=".log", dir=STATE.SPOOL_DIR)
        spool_path = Path(name)
        fp = os.fdopen(fd, "wb", buffering=0)
        proc = _start_shell(command, stdout=subprocess.PIPE, bufsize=0)
    except (OSError, ValueError) as e:
        if fp is not None:
            fp.close()
        if spool_path is not None:
            spool_path.unlink(missing_ok=True)
        return f"ERROR: failed to start background job: {e}"
    job = {"id": jid, "command": command, "pid": proc.pid, "proc": proc,
           "spool_path": spool_path, "started": time.monotonic(), "log_truncated": False}

    def capture():
        remaining = SPOOL_MAX_BYTES
        with fp, proc.stdout:
            try:
                for data in iter(lambda: proc.stdout.read(64 * 1024), b""):
                    if len(data) > remaining:
                        job["log_truncated"] = True
                    if remaining > 0:
                        fp.write(data[:remaining])
                        remaining = max(0, remaining - len(data))
            except OSError as e:
                job["log_error"] = str(e)

    job["reader"] = threading.Thread(target=capture, daemon=True)
    job["reader"].start()
    with _BG_JOBS_LOCK:
        _BG_JOBS[jid] = job
        if len(_BG_JOBS) > 50:
            done_ids = [k for k, v in _BG_JOBS.items() if v["proc"].poll() is not None]
            for old_id in done_ids[:max(0, len(_BG_JOBS) - 50)]:
                _BG_JOBS.pop(old_id, None)
    return f"[started background job {jid}, pid={proc.pid}, log={spool_path}]"

def tool_jobs(action: str = "list", job_id: str = "", tail_lines: int = 80) -> str:
    """Manage background bash jobs: action = list | read | kill."""
    action = (action or "list").strip().lower()
    if action == "list":
        with _BG_JOBS_LOCK:
            items = list(_BG_JOBS.values())
        if not items:
            return "(no background jobs)"
        lines = []
        for j in items:
            rc = j["proc"].poll()
            st = "running" if rc is None else f"exit {rc}"
            age = int(time.monotonic() - j["started"])
            lines.append(f"{j['id']}  [{st}]  pid={j['pid']}  {age}s  {j['command'][:80]}")
        return "\n".join(lines)
    with _BG_JOBS_LOCK:
        job = _BG_JOBS.get(job_id)
    if job is None:
        return f"ERROR: unknown job '{job_id}' (use jobs(action='list'))"
    if action == "read":
        rc = job["proc"].poll()
        st = "running" if rc is None else f"exit {rc}"
        if rc is not None:
            job["reader"].join(timeout=0.1)
        try:
            with job["spool_path"].open("rb") as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - MAX_BYTES))
                text = f.read(MAX_BYTES).decode("utf-8", "replace")
        except OSError as e:
            return f"ERROR: cannot read job log: {e}"
        tail_n = max(1, min(int(tail_lines or 80), 500))
        lines = text.splitlines()[-tail_n:]
        body = "\n".join(lines).encode("utf-8")[-MAX_BYTES:].decode("utf-8", "ignore")
        notes = []
        if size > MAX_BYTES:
            notes.append(f"[showing at most {MAX_BYTES} bytes from the log tail]")
        if job["log_truncated"]:
            notes.append(f"[log capped at {SPOOL_MAX_BYTES} bytes]")
        if job.get("log_error"):
            notes.append(f"[log capture failed: {job['log_error']}]")
        return "\n".join([f"[{job['id']} {st}]", body or "(no output yet)", *notes])
    if action == "kill":
        proc = job["proc"]
        if proc.returncode is None:
            _kill_process_tree(proc)
        job["reader"].join(timeout=0.1)
        return f"[{job['id']} stopped (exit {proc.poll()})]"
    return f"ERROR: unknown action '{action}' (use list, read, or kill)"

def tool_bash(command: str, timeout: int = BASH_TIMEOUT, background: bool = False) -> str:
    """Run a command with live output, bounded memory, and real cancellation.

    Set background=True to start a long-running process (dev server, watcher)
    and inspect/stop it via the `jobs` tool.
    """
    if background:
        return _start_bg_job(command)
    ctx = _tool_context()
    abort_evt = ctx.get("abort_evt")
    events = ctx.get("event_queue")
    call_id = ctx.get("tool_call_id")
    try:
        ensure_private_directory(STATE.SPOOL_DIR)
        fd, spool_name = tempfile.mkstemp(prefix="bash-", suffix=".log", dir=STATE.SPOOL_DIR)
    except OSError as e:
        return f"ERROR: cannot create a command log: {e}"
    spool_path = Path(spool_name)
    proc = None
    reader_thread = None
    chunks = queue.Queue(maxsize=256)  # ~1MiB backpressure at 4KiB reads
    stop_reader = threading.Event()
    spool_complete = True
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    tail = bytearray()
    total_bytes = 0
    timed_out = False
    aborted = False
    started = time.monotonic()

    def reader(pipe):
        def send(data):
            while not stop_reader.is_set():
                try:
                    chunks.put(data, timeout=0.05)
                    return
                except queue.Full:
                    continue

        with pipe:
            try:
                while not stop_reader.is_set():
                    data = pipe.read(4096)
                    if not data:
                        break
                    send(data)
            except (OSError, ValueError):
                pass
            finally:
                send(None)

    def emit_output(data):
        text = decoder.decode(data)
        if not text:
            return
        if events is not None:
            try:
                congested = events.qsize() > OUTPUT_QUEUE_LIMIT
            except (AttributeError, NotImplementedError):
                congested = False
            if not congested:
                events.put(("tool_output", call_id, text))
        if ctx.get("plain_output"):
            sys.stderr.write(text)
            sys.stderr.flush()
        _emit({"type": "bash_output", "tool_call_id": call_id, "chunk": text})

    try:
        with os.fdopen(fd, "wb") as spool:
            proc = _start_shell(command, stdout=subprocess.PIPE, bufsize=0)
            reader_thread = threading.Thread(target=reader, args=(proc.stdout,),
                                             daemon=True)
            reader_thread.start()
            while True:
                if abort_evt is not None and abort_evt.is_set():
                    aborted = True
                    _kill_process_tree(proc)
                    break
                if timeout and time.monotonic() - started > timeout:
                    timed_out = True
                    _kill_process_tree(proc)
                    break
                try:
                    data = chunks.get(timeout=0.05)
                except queue.Empty:
                    data = ...
                if data is None:
                    break
                if data is not ...:
                    remaining = max(0, SPOOL_MAX_BYTES - total_bytes)
                    if remaining:
                        spool.write(data[:remaining])
                    if remaining < len(data):
                        spool_complete = False
                    total_bytes += len(data)
                    tail.extend(data)
                    if len(tail) > MAX_BYTES * 2:
                        del tail[:len(tail) - MAX_BYTES * 2]
                    emit_output(data)
                elif not reader_thread.is_alive() and proc.poll() is not None:
                    break
            while proc.poll() is None and not timed_out and not aborted:
                if abort_evt is not None and abort_evt.is_set():
                    aborted = True
                    _kill_process_tree(proc)
                elif timeout and time.monotonic() - started > timeout:
                    timed_out = True
                    _kill_process_tree(proc)
                else:
                    time.sleep(0.05)
            if timed_out or aborted:
                stop_reader.set()
            reader_thread.join(timeout=1)
            spool.flush()
        final_text = decoder.decode(b"", final=True)
        if final_text:
            if events is not None:
                events.put(("tool_output", call_id, final_text))
            if ctx.get("plain_output"):
                sys.stderr.write(final_text)
                sys.stderr.flush()
            _emit({"type": "bash_output", "tool_call_id": call_id, "chunk": final_text})
        out = tail.decode("utf-8", "replace")
        if aborted:
            spool_path.unlink(missing_ok=True)
            raise KeyboardInterrupt
        if timed_out:
            return (f"ERROR: command timed out after {timeout}s\npartial output:\n{out[-2000:]}"
                    f"\ncommand log: {spool_path}")
        header = f"[exit {proc.returncode}]"
        body, truncated, note = truncate_tail(out)
        if total_bytes > len(tail) or truncated:
            note = (note + " " if note else "") + (
                (f"full output: {spool_path}" if spool_complete else
                 f"partial output (spool capped at {SPOOL_MAX_BYTES} bytes): {spool_path}"))
            truncated = True
        else:
            try:
                spool_path.unlink()
            except OSError:
                pass
        return f"{header}\n{body}" + (f"\n{note}" if truncated else "")
    except (OSError, ValueError) as e:
        try:
            spool_path.unlink()
        except OSError:
            pass
        return f"ERROR: {e}"
    finally:
        stop_reader.set()
        if proc is not None:
            if proc.returncode is None:
                _kill_process_tree(proc)
            if proc.stdout is not None:
                proc.stdout.close()
            if reader_thread is not None and reader_thread.is_alive():
                reader_thread.join(timeout=0.1)

GREP_MAX_LINE_LENGTH = 500  # truncate overly long match lines (pi-style)

def _capture_search(cmd: list[str], max_results: int, files_only: bool, as_json: bool):
    """Read output incrementally with limits on records, record size, and total output."""
    proc = subprocess.Popen(cmd, cwd=STATE.CWD, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=(os.name == "posix"))
    rows = []
    stderr = bytearray()
    capped = False

    def capture_rows():
        nonlocal capped
        size = 2 if as_json else 0
        # A path and line number can precede the matching text.
        record_limit = 8 * 1024
        with proc.stdout as stream:
            while raw := stream.readline(record_limit):
                complete = raw.endswith(b"\n")
                if as_json and not files_only:
                    # The filename separator marks the end of paths containing newlines.
                    while b"\0" not in raw and complete and len(raw) < record_limit:
                        rest = stream.readline(record_limit - len(raw))
                        if not rest:
                            break
                        raw += rest
                        complete = rest.endswith(b"\n")
                if len(raw) == record_limit and not complete:
                    while rest := stream.readline(record_limit):
                        if rest.endswith(b"\n"):
                            break
                text = raw.decode("utf-8", "replace").rstrip("\r\n")
                if as_json and not files_only:
                    filename, separator, rest = text.partition("\0")
                    line, colon, match = rest.partition(":")
                    if not separator or not colon or not line.isdecimal():
                        continue
                    text = match
                if not files_only and (len(text) > GREP_MAX_LINE_LENGTH or not complete
                                       and len(raw) == record_limit):
                    text = text[:GREP_MAX_LINE_LENGTH] + "..."
                item = {"file": filename, "line": int(line), "text": text} if as_json and not files_only else text
                row = json.dumps(item, ensure_ascii=False) if as_json else item
                extra = len(row.encode("utf-8")) + (2 if as_json else 1)
                if len(rows) >= max_results or size + extra > MAX_BYTES:
                    capped = True
                    return
                rows.append(row)
                size += extra

    def capture_errors():
        with proc.stderr as stream:
            for chunk in iter(lambda: stream.read(4096), b""):
                stderr.extend(chunk[:max(0, MAX_BYTES - len(stderr))])

    rows_reader = threading.Thread(target=capture_rows, daemon=True)
    err_reader = threading.Thread(target=capture_errors, daemon=True)
    readers = [rows_reader, err_reader]
    abort_evt = _tool_context().get("abort_evt")
    deadline = time.monotonic() + BASH_TIMEOUT
    try:
        for reader in readers:
            reader.start()
        while proc.poll() is None or any(reader.is_alive() for reader in readers):
            if abort_evt is not None and abort_evt.is_set():
                raise KeyboardInterrupt
            if time.monotonic() >= deadline:
                raise TimeoutError("search timed out")
            if rows_reader.is_alive():
                rows_reader.join(timeout=0.05)
            if capped and not rows_reader.is_alive():
                _kill_process_tree(proc)
                err_reader.join(timeout=0.5)
                break
            if not rows_reader.is_alive():
                if err_reader.is_alive():
                    err_reader.join(timeout=0.05)
                elif proc.poll() is None:
                    time.sleep(0.05)
    finally:
        if proc.returncode is None:
            _kill_process_tree(proc)
        for stream, reader in zip((proc.stdout, proc.stderr), readers):
            if reader.ident is None:
                stream.close()
    return proc.returncode, rows, stderr.decode("utf-8", "replace").strip(), capped

def tool_search(pattern: str, path: str = ".", ignore_case: bool = False,
                context: int = 0, before: int = 0, after: int = 0,
                max_results: int = 200, glob: str = "",
                files_only: bool = False, format: str = "text") -> str:
    target = _resolve(path)
    if not target.exists():
        return f"ERROR: no such path: {target}"
    as_json = format == "json"
    max_results = max(0, min(max_results, MAX_LINES))
    if max_results == 0:
        return "[]" if as_json else "no matches"
    if shutil.which("rg"):
        cmd = ["rg", "--no-heading", "--color=never", "--no-config"]
        if files_only:
            cmd.append("--files-with-matches")
        else:
            cmd.append("--line-number")
            if as_json:
                cmd += ["--with-filename", "--null"]
        if glob:
            cmd += ["--glob", glob]
    else:
        cmd = ["grep", "-rl" if files_only else "-rn",
               "--exclude-dir=.git", "--exclude-dir=node_modules",
               "--exclude-dir=__pycache__", "-E"]
        if as_json and not files_only:
            cmd += ["-H", "-Z"]
        if glob:
            cmd.append(f"--include={glob}")
    if ignore_case:
        cmd.append("-i")
    if not files_only and not as_json:
        for option, count in (("-C", context), ("-B", before), ("-A", after)):
            if count and count > 0:
                cmd += [option, str(min(count, MAX_LINES))]
    cmd += ["-m", str(max_results), "-e", pattern, "--", str(target)]
    try:
        returncode, rows, error, capped = _capture_search(cmd, max_results, files_only, as_json)
    except (OSError, ValueError) as e:
        return f"ERROR: {e}"
    if not capped and returncode == 1:
        return "[]" if as_json else "no matches"
    if not capped and returncode != 0 and not rows:
        return f"ERROR: {error or f'search exited with status {returncode}'}"
    if as_json:
        return "[" + ", ".join(rows) + "]"
    if capped:
        rows.append(f"[search output capped after {len(rows)} results]")
    return "\n".join(rows)

def tool_ls(path: str = ".") -> str:
    target = _resolve(path)
    try:
        tinfo = target.lstat()
    except OSError:
        return f"ERROR: no such path: {target}"
    if stat.S_ISLNK(tinfo.st_mode):
        try:
            tinfo = target.stat()
        except OSError:
            try:
                return f"{target} -> {os.readlink(target)} (broken symlink)"
            except OSError:
                return f"{target} (broken symlink)"
    if not stat.S_ISDIR(tinfo.st_mode):
        return f"{target} ({tinfo.st_size} bytes)"
    entries = []
    try:
        for child in sorted(target.iterdir()):
            if child.name.startswith("."):
                continue
            try:
                linfo = child.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(linfo.st_mode):
                try:
                    sinfo = child.stat()
                except OSError:
                    try:
                        entries.append(f"{child.name} -> {os.readlink(child)} (broken symlink)")
                    except OSError:
                        entries.append(f"{child.name} (broken symlink)")
                else:
                    if stat.S_ISDIR(sinfo.st_mode):
                        entries.append(f"{child.name}/")
                    else:
                        entries.append(f"{child.name} ({sinfo.st_size}B)")
            elif stat.S_ISDIR(linfo.st_mode):
                entries.append(f"{child.name}/")
            else:
                entries.append(f"{child.name} ({linfo.st_size}B)")
    except OSError as e:
        return f"ERROR: {e}"
    return f"{target}:\n" + ("\n".join(entries) or "(empty)")


__all__ = [n for n in globals() if not n.startswith("__") and n not in {"ast", "codecs", "difflib", "hashlib", "json", "os", "queue", "re", "shutil", "signal", "stat", "subprocess", "sys", "tempfile", "threading", "time", "unicodedata", "Path", "STATE", "BUILTIN_PROVIDERS", "_emit"}]
