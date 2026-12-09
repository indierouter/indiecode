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
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from .common import file_lock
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
        lb = len(line.encode("utf-8", "replace")) + (1 if out else 0)
        if nbytes + lb > max_bytes:
            break
        out.append(line)
        nbytes += lb
    out.reverse()
    note = (f"[truncated: kept last {len(out)}/{total_lines} lines, "
            f"{nbytes}/{total_bytes} bytes]")
    return "\n".join(out), True, note

def spool_output(content: str, tag: str) -> str:
    """Write full output to disk; return the path."""
    STATE.SPOOL_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE.SPOOL_DIR / f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}_{tag}.txt"
    try:
        path.write_text(content)
        return str(path)
    except OSError:
        return ""

def _resolve(path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else (STATE.CWD / p)

def _file_hash_key(p: Path) -> str:
    try:
        return str(p.resolve())
    except OSError:
        return str(p)

def _record_file_hash(p: Path, text: str):
    runtime = _tool_context().get("runtime")
    if runtime is None:
        return
    hashes = runtime.local_state.setdefault("file_hashes", {})
    hashes[_file_hash_key(p)] = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()

def _check_stale_file(p: Path, current_text: str) -> str | None:
    runtime = _tool_context().get("runtime")
    if runtime is None:
        return None
    expected = runtime.local_state.get("file_hashes", {}).get(_file_hash_key(p))
    if not expected:
        return None
    actual = hashlib.sha256(current_text.encode("utf-8", "replace")).hexdigest()
    if actual != expected:
        return (f"ERROR: stale file: {p} changed on disk since your last read/edit; "
                "re-read it before editing to avoid clobbering external changes")
    return None

_OUTLINE_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?(?:def|class|function|interface|type|struct|enum|trait|impl|fn)\s+[A-Za-z_][\w]*")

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
            if out:
                return "\n".join(out) + f"\n[outline: {p} — {len(lines)} lines total]"
        except SyntaxError:
            pass
    for idx, ln in enumerate(lines, 1):
        if _OUTLINE_RE.match(ln):
            out.append(f"{idx:>6}| {ln[:140]}")
    if not out:
        return f"[outline: {p} — no top-level symbols detected in {len(lines)} lines]"
    body, truncated, note = truncate_lines("\n".join(out))
    return body + f"\n[outline: {p} — {len(lines)} lines total]" + (f" {note}" if truncated else "")

def tool_read(path: str, offset: int = 1, limit: int = MAX_LINES, outline: bool = False) -> str:
    p = _resolve(path)
    if not p.exists():
        return f"ERROR: no such file: {p}"
    if not p.is_file():
        return f"ERROR: not a file: {p}"
    if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        return f"[image file: {p} ({p.stat().st_size} bytes) — attach with @{path} in a user prompt to view]"
    try:
        with open(p, "rb") as bf:
            head_bytes = bf.read(8192)
        if b"\x00" in head_bytes:
            return f"ERROR: binary file: {p} ({p.stat().st_size} bytes) — cannot display as text"
        raw_text = _read_preserving_newlines(p)
        _record_file_hash(p, raw_text)
        text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    except Exception as e:
        return f"ERROR: {e}"
    if outline:
        return _extract_outline(p, text)
    lines = text.splitlines()
    total = len(lines)
    start = max(1, offset)
    chunk = lines[start - 1: start - 1 + limit]
    body, truncated, note = truncate_lines("\n".join(chunk))
    numbered = [f"{i:>6}| {l}" for i, l in enumerate(body.split("\n"), start)]
    out = "\n".join(numbered)
    footer = f"[file: {p} — {total} lines total, showing {start}..{start + len(chunk) - 1}]"
    if truncated:
        footer += " " + note
    return out + "\n" + footer

DIFF_CONTEXT = 2      # context lines around each edit in diff previews
DIFF_MAX_LINES = 50   # cap: previews are for verification, not fidelity

def _diff_preview(before: str, after: str, path_label: str) -> str:
    """Compact unified diff of a file change (stdlib difflib — no git needed,
    works on the in-memory strings the tool already holds). Capped so huge
    edits don't burn context; the model can `read` if it needs full fidelity."""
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
    return body.rstrip("\n")

def confirmation_preview(name: str, args: dict) -> str:
    """Preview a proposed write/edit BEFORE approval, without mutating files.
    Exact edit matches are previewed; fuzzy/ambiguous matches are left to the
    tool's normal validation rather than guessing in a security prompt."""
    if name not in ("write", "edit"):
        return ""
    p = _resolve(str(args.get("path", "")))
    try:
        before = _read_preserving_newlines(p) if p.is_file() else ""
    except OSError:
        return ""
    if name == "write":
        after = str(args.get("content", ""))
    else:
        edits = args.get("edits")
        if edits is None and args.get("old_text") is not None:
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
            if not isinstance(old, str) or after.count(old) != 1:
                return "(exact diff unavailable: fuzzy or ambiguous edit)"
            after = after.replace(old, str(new), 1)
    return _diff_preview(before, after, str(p))

def _syntax_check(p: Path, text: str) -> str:
    """Fast in-process syntax check for Python files (zero subprocesses)."""
    if p.suffix.lower() != ".py":
        return ""
    try:
        compile(text, str(p), "exec")
        return ""
    except SyntaxError as e:
        loc = f"line {e.lineno}" + (f", col {e.offset}" if e.offset else "")
        return f"\n[syntax warning ({p.name} {loc}): {e.msg}]"

def tool_write(path: str, content: str) -> str:
    p = _resolve(path)
    with file_lock(p):
        p.parent.mkdir(parents=True, exist_ok=True)
        before = _read_preserving_newlines(p) if p.exists() else None
        with open(p, "w", newline="", errors="replace") as f:
            f.write(content)
        _record_file_hash(p, content)
    warn = _syntax_check(p, content)
    if before is None:
        return f"wrote {len(content)} chars to {p} (new file){warn}"
    preview = _diff_preview(before, content, str(p))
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
    while end > 0 and s[end - 1] in " \t\f\v":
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
    widen to touched lines, preserve unmatched parts of those lines and all
    untouched lines (including CRLF endings). Returns (new_text, None) or
    (None, reason)."""
    norm_old = normalize_for_fuzzy(old)
    if not norm_old:
        return None, "empty oldText"
    orig_lines = _split_lines_with_endings(text)
    line_contents = [re.sub(r"(\r\n|\r|\n)$", "", l) for l in orig_lines]
    endings = [l[len(lc):] for l, lc in zip(orig_lines, line_contents)]
    norm_contents, maps = [], []
    for lc in line_contents:
        nc, m = _normalize_line_with_map(lc)
        norm_contents.append(nc)
        maps.append(m)
    norm_text = "\n".join(norm_contents)
    idx = norm_text.find(norm_old)
    if idx == -1:
        return None, "not found"
    if norm_text.find(norm_old, idx + 1) != -1:
        return None, "ambiguous"
    end = idx + len(norm_old)
    # line spans in normalized text
    spans, off = [], 0
    for nc in norm_contents:
        spans.append((off, off + len(nc)))
        off += len(nc) + 1
    def line_of(pos):
        for i, (s, e) in enumerate(spans):
            if pos < e:
                return i
        return len(spans) - 1
    start_line = line_of(idx)
    end_line = line_of(end - 1)
    # normalized columns of the match within first/last touched lines
    c1 = idx - spans[start_line][0]
    c2 = (end - 1) - spans[end_line][0] + 1  # exclusive
    # map back to original columns
    orig_c1 = maps[start_line][c1] if maps[start_line] else 0
    orig_c2 = maps[end_line][c2 - 1] + 1 if maps[end_line] else 0
    new_lines = new.split("\n")
    ending = endings[start_line] or "\n"
    out = []
    if start_line == end_line:
        # single line: replace [orig_c1, orig_c2), keep prefix/suffix of the line
        prefix = line_contents[start_line][:orig_c1]
        suffix = line_contents[start_line][orig_c2:]
        if len(new_lines) == 1:
            out.append(prefix + new_lines[0] + suffix + endings[start_line])
        else:
            out.append(prefix + new_lines[0] + ending)
            for l in new_lines[1:-1]:
                out.append(l + ending)
            out.append(new_lines[-1] + suffix + endings[start_line])
    else:
        # multi-line: first line keeps its prefix, last line keeps its suffix,
        # middle original lines are dropped
        prefix = line_contents[start_line][:orig_c1]
        suffix = line_contents[end_line][orig_c2:]
        out.append(prefix + new_lines[0] + ending)
        for l in new_lines[1:-1]:
            out.append(l + ending)
        out.append(new_lines[-1] + suffix + endings[end_line])
    result = ("".join(orig_lines[:start_line]) + "".join(out)
              + "".join(orig_lines[end_line + 1:]))
    return result, None

def _closest_match_hint(text: str, needle: str) -> str:
    """Find the closest matching window in `text` to save a read round-trip on failed edits."""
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
    if not p.exists():
        return f"ERROR: no such file: {p}"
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
    n_fuzzy = 0
    with file_lock(p):
        # re-read under the lock so parallel writers can't interleave
        text = _read_preserving_newlines(p)
        stale_err = _check_stale_file(p, text)
        if stale_err:
            return stale_err
        before = text
        for i, e in enumerate(edits):
            if not isinstance(e, dict):
                return f"ERROR: edits[{i}] is not an object"
            old = e.get("oldText", e.get("old_text"))
            new = e.get("newText", e.get("new_text"))
            if not isinstance(old, str) or not isinstance(new, str):
                return f"ERROR: edits[{i}] missing oldText/newText"
            n = text.count(old)
            if n == 1:
                text = text.replace(old, new, 1)
                continue
            if n == 0:
                candidate, reason = _fuzzy_replace(text, old, new)
                if candidate is None:
                    if reason == "ambiguous":
                        return (f"ERROR: edits[{i}].oldText matches multiple locations "
                                f"(fuzzy); make it more specific")
                    hint = _closest_match_hint(text, old)
                    return f"ERROR: edits[{i}].oldText not found in file (exact or fuzzy){hint}"
                text = candidate
                n_fuzzy += 1
                continue
            return f"ERROR: edits[{i}].oldText matches {n} locations; make it more specific"
        with open(p, "w", newline="", errors="replace") as f:
            f.write(text)
        _record_file_hash(p, text)
    suffix = f" ({n_fuzzy} via fuzzy match)" if n_fuzzy else ""
    preview = _diff_preview(before, text, str(p))
    note = f"\n{preview}" if preview else ""
    warn = _syntax_check(p, text)
    return (f"edited {p} ({len(edits)} replacement{'s' if len(edits) > 1 else ''})"
            f"{suffix}{note}{warn}")

def _read_preserving_newlines(p: Path) -> str:
    """Read a file WITHOUT universal-newline translation (keeps CRLF intact)."""
    with open(p, "r", newline="", errors="replace") as f:
        return f.read()

def _kill_process_tree(proc: subprocess.Popen):
    """Terminate a shell and its children; escalate to SIGKILL if needed."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
        proc.wait(timeout=0.5)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
    except OSError:
        proc.kill()

def _sanitized_bash_env() -> dict:
    """Build subprocess env for tool_bash. Strips configured provider API key
    env vars by default so untrusted scripts cannot exfiltrate them."""
    env = dict(os.environ)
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

_BG_JOBS: dict = {}
_BG_JOBS_LOCK = threading.Lock()
_BG_JOB_SEQ = 0

def _cleanup_bg_jobs():
    with _BG_JOBS_LOCK:
        jobs = list(_BG_JOBS.values())
    for job in jobs:
        proc = job.get("proc")
        if proc is not None and proc.poll() is None:
            _kill_process_tree(proc)
        fp = job.get("fp")
        if fp is not None:
            try:
                fp.close()
            except OSError:
                pass

def _start_bg_job(command: str) -> str:
    global _BG_JOB_SEQ
    STATE.SPOOL_DIR.mkdir(parents=True, exist_ok=True)
    with _BG_JOBS_LOCK:
        _BG_JOB_SEQ += 1
        jid = f"bg-{_BG_JOB_SEQ}"
    spool_path = STATE.SPOOL_DIR / f"{jid}-{os.getpid()}.log"
    fp = open(spool_path, "wb")
    try:
        proc = subprocess.Popen(
            command, shell=True, cwd=STATE.CWD, env=_sanitized_bash_env(),
            stdout=fp, stderr=subprocess.STDOUT, start_new_session=True)
    except Exception as e:
        fp.close()
        spool_path.unlink(missing_ok=True)
        return f"ERROR: failed to start background job: {e}"
    with _BG_JOBS_LOCK:
        _BG_JOBS[jid] = {"id": jid, "command": command, "pid": proc.pid,
                         "proc": proc, "fp": fp, "spool_path": spool_path,
                         "started": time.monotonic()}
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
        try:
            text = job["spool_path"].read_text(errors="replace")
        except OSError as e:
            return f"ERROR: cannot read job log: {e}"
        tail_n = max(1, min(int(tail_lines or 80), 500))
        lines = text.splitlines()[-tail_n:]
        body, truncated, note = truncate_tail("\n".join(lines))
        return f"[{job['id']} {st}]\n{body or '(no output yet)'}" + (f"\n{note}" if truncated else "")
    if action == "kill":
        proc = job["proc"]
        if proc.poll() is None:
            _kill_process_tree(proc)
        try:
            job["fp"].close()
        except OSError:
            pass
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
    STATE.SPOOL_DIR.mkdir(parents=True, exist_ok=True)
    fd, spool_name = tempfile.mkstemp(prefix="bash-", suffix=".log", dir=STATE.SPOOL_DIR)
    spool_path = Path(spool_name)
    proc = None
    chunks = queue.Queue(maxsize=256)  # ~1MiB backpressure at 4KiB reads
    spool_complete = True
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    tail = bytearray()
    total_bytes = 0
    timed_out = False
    aborted = False
    started = time.monotonic()

    def reader(pipe):
        try:
            while True:
                data = pipe.read(4096)
                if not data:
                    break
                chunks.put(data)
        finally:
            chunks.put(None)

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
            proc = subprocess.Popen(
                command, shell=True, cwd=STATE.CWD, env=_sanitized_bash_env(),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=0, start_new_session=True)
            reader_thread = threading.Thread(target=reader, args=(proc.stdout,),
                                             daemon=True)
            reader_thread.start()
            while True:
                if abort_evt is not None and abort_evt.is_set():
                    aborted = True
                    _kill_process_tree(proc)
                if timeout and time.monotonic() - started > timeout:
                    timed_out = True
                    _kill_process_tree(proc)
                try:
                    data = chunks.get(timeout=0.05)
                except queue.Empty:
                    data = ...
                if data is None:
                    break
                if data is not ...:
                    if total_bytes + len(data) <= SPOOL_MAX_BYTES:
                        spool.write(data)
                    else:
                        spool_complete = False
                    total_bytes += len(data)
                    tail.extend(data)
                    if len(tail) > MAX_BYTES * 2:
                        del tail[:len(tail) - MAX_BYTES * 2]
                    emit_output(data)
                elif proc.poll() is not None and not reader_thread.is_alive():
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
            reader_thread.join(timeout=1)
            spool.flush()
        emit_output(b"")  # no-op; final decoder flush below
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
            raise KeyboardInterrupt
        if timed_out:
            return (f"ERROR: command timed out after {timeout}s\n"
                    f"partial output:\n{out[-2000:]}")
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
    except FileNotFoundError as e:
        try:
            spool_path.unlink()
        except OSError:
            pass
        return f"ERROR: {e}"
    finally:
        if proc is not None and proc.poll() is None:
            _kill_process_tree(proc)

GREP_MAX_LINE_LENGTH = 500  # truncate overly long match lines (pi-style)

def tool_search(pattern: str, path: str = ".", ignore_case: bool = False,
                context: int = 0, before: int = 0, after: int = 0,
                max_results: int = 200, glob: str = "",
                files_only: bool = False, format: str = "text") -> str:
    target = _resolve(path)
    if not target.exists():
        return f"ERROR: no such path: {target}"
    has_rg = bool(shutil.which("rg"))
    use_rg_json = has_rg and format == "json" and not files_only
    if has_rg:
        # ripgrep: respects .gitignore, much faster
        cmd = ["rg", "--no-heading", "--color=never"]
        if use_rg_json:
            cmd.append("--json")
        elif files_only:
            cmd.append("--files-with-matches")
        else:
            cmd.append("--line-number")
        if ignore_case:
            cmd.append("-i")
        if context and not files_only and not use_rg_json:
            cmd += ["-C", str(context)]
        if before and not files_only and not use_rg_json:
            cmd += ["-B", str(before)]
        if after and not files_only and not use_rg_json:
            cmd += ["-A", str(after)]
        if glob:
            cmd += ["--glob", glob]
        cmd += ["-m", str(max_results), "-e", pattern, str(target)]
    else:
        cmd = ["grep", "-rl" if files_only else "-rn",
               "--exclude-dir=.git", "--exclude-dir=node_modules",
               "--exclude-dir=__pycache__", "-E"]
        if glob:
            cmd.append(f"--include={glob}")
        if ignore_case:
            cmd.append("-i")
        if context and not files_only:
            cmd += ["-C", str(context)]
        if before and not files_only:
            cmd += ["-B", str(before)]
        if after and not files_only:
            cmd += ["-A", str(after)]
        cmd += ["-m", str(max_results), pattern, str(target)]
    proc = subprocess.Popen(cmd, cwd=STATE.CWD, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True,
                            start_new_session=(os.name == "posix"))
    abort_evt = _tool_context().get("abort_evt")
    deadline = time.monotonic() + BASH_TIMEOUT
    timed_out = False
    while True:
        try:
            stdout, stderr = proc.communicate(timeout=0.1)
            break
        except subprocess.TimeoutExpired:
            if abort_evt is not None and abort_evt.is_set():
                _kill_process_tree(proc)
                proc.communicate()
                raise KeyboardInterrupt
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_process_tree(proc)
                stdout, stderr = proc.communicate()
                break
    if timed_out:
        return "ERROR: search timed out"
    r = subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    if r.returncode == 1:
        return "[]" if format == "json" else "no matches"
    if r.returncode > 1 and not r.stdout:
        return f"ERROR: {r.stderr.strip()}"
    if use_rg_json:
        items = []
        for raw_ln in r.stdout.splitlines():
            try:
                ev = json.loads(raw_ln)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "match":
                d = ev.get("data") or {}
                fpath = (d.get("path") or {}).get("text", "")
                lno = d.get("line_number")
                ltxt = ((d.get("lines") or {}).get("text") or "").rstrip("\r\n")
                if len(ltxt) > GREP_MAX_LINE_LENGTH:
                    ltxt = ltxt[:GREP_MAX_LINE_LENGTH] + "..."
                if fpath and lno is not None:
                    items.append({"file": fpath, "line": int(lno), "text": ltxt})
                    if len(items) >= max_results:
                        break
        return json.dumps(items)
    raw_lines = r.stdout.splitlines()
    capped = len(raw_lines) > max_results
    lines = [l if len(l) <= GREP_MAX_LINE_LENGTH else l[:GREP_MAX_LINE_LENGTH] + "..."
             for l in raw_lines[:max_results]]
    if format == "json":
        if files_only:
            return json.dumps(lines)
        items = []
        for l in lines:
            for m in re.finditer(r":(\d+):", l):
                cand_file = l[:m.start()]
                if _resolve(cand_file).exists() or ":" not in cand_file:
                    items.append({"file": cand_file, "line": int(m.group(1)), "text": l[m.end():]})
                    break
        return json.dumps(items)
    body, truncated, note = truncate_lines("\n".join(lines))
    extra = f"\n[capped at {max_results} results ({len(raw_lines)} total)]" if capped and not truncated else ""
    return body + (f"\n{note}" if truncated else "") + extra

def tool_ls(path: str = ".") -> str:
    target = _resolve(path)
    if not target.exists():
        return f"ERROR: no such path: {target}"
    if target.is_file():
        return f"{target} ({target.stat().st_size} bytes)"
    entries = []
    try:
        for child in sorted(target.iterdir()):
            if child.name.startswith("."):
                continue
            if child.is_dir():
                entries.append(f"{child.name}/")
            else:
                entries.append(f"{child.name} ({child.stat().st_size}B)")
    except OSError as e:
        return f"ERROR: {e}"
    return f"{target}:\n" + ("\n".join(entries) or "(empty)")


__all__ = [n for n in globals() if not n.startswith("__") and n not in {"ast", "codecs", "difflib", "hashlib", "json", "os", "queue", "re", "shutil", "signal", "subprocess", "sys", "tempfile", "threading", "time", "unicodedata", "datetime", "timezone", "Path", "STATE", "BUILTIN_PROVIDERS", "_emit"}]
