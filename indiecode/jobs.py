"""Private, durable local queue. An inherited flock prevents overlapping attempts."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit

from .state import STATE, _emit, _redact
from .tools.common import ensure_private_directory, write_private_json

ACTIVE = ("queued", "running", "cancelling")
FIELDS = "id,status,cwd,attempt,created,available,updated,session,exit_code,detail"
ROOT = Path(__file__).resolve().parents[1]


def _root():
    return STATE.HARNESS_HOME.resolve() / "jobs"


@contextlib.contextmanager
def database():
    root = _root()
    ensure_private_directory(root)
    if root.is_symlink() or root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o077:
        raise PermissionError(f"private job directory required: {root} (chmod 700)")
    path = root / "queue.sqlite"
    os.close(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
    with contextlib.closing(sqlite3.connect(path, timeout=15, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS jobs(
          id INTEGER PRIMARY KEY AUTOINCREMENT, status TEXT NOT NULL, cwd TEXT NOT NULL,
          attempt INTEGER DEFAULT 0, created REAL, available REAL, updated REAL,
          session TEXT, exit_code INTEGER, detail TEXT, submission TEXT UNIQUE, spec TEXT)""")
        yield db


def _get(db, job):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
    if not row:
        raise ValueError(f"no such job: {job}")
    return row


def _public(row):
    return {k: row[k] for k in FIELDS.split(",")}


def _show(row):
    if STATE.JSON_MODE:
        _emit({"type": "job", **_public(row)})
    else:
        print(f"{row['id']:5} {row['status']:12} attempt {row['attempt']}  "
              f"{row['cwd']}  {row['detail'] or ''}")


def _python(code):
    # Avoid importing Python files in the submitted workspace. Also works in a zipapp.
    return [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r}); " + code]


def _launch(job):
    subprocess.Popen(_python(f"from indiecode.jobs import run; run({job})"),
                     start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     env={**os.environ, "INDIECODE_HOME": str(STATE.HARNESS_HOME.resolve())})


def submit(args, prompt):
    if args.api_key is not None or args.api_key_file or args.trust or args.yolo or args.resume or args.worker:
        raise ValueError("background jobs disallow inline keys, trust, yolo, worker and resume")
    if args.base_url:
        url = urlsplit(args.base_url)
        if url.username is not None or url.query or url.fragment or url.scheme not in ("http", "https"):
            raise ValueError("use a provider name or HTTP(S) URL without credentials or query")
    mode = STATE.PERMISSIONS.get("mode", STATE.MODE)
    if mode == "yolo" or (args.retries and mode != "plan"):
        raise ValueError("background jobs require plan or edit mode and retries require --plan")
    if args.idempotency_key is not None and not 1 <= len(args.idempotency_key.strip()) <= 200:
        raise ValueError("invalid idempotency key")
    if len(prompt.encode()) > 1024 * 1024:
        raise ValueError("background prompts must fit in 1 MiB")
    cwd = str(STATE.CWD.resolve())
    flags = ["run", "--stdin", "--json", "--no-extensions", "--cwd", cwd]
    if args.no_checkpoint:
        flags.append("--no-checkpoint")
    if args.recall:
        flags.append("--recall")
    if mode == "plan":
        flags.append("--plan")
    for key in ("provider", "model", "fallback_model", "base_url", "effort", "codemode", "verify",
                "verify_timeout", "max_rounds", "repair_attempts", "max_tokens", "max_cost_usd"):
        value = getattr(args, key)
        if value is not None:
            flags.append("--" + key.replace("_", "-") + "=" + str(value))
    identity = Path(cwd).stat()
    spec = json.dumps(dict(environment=os.getenv("INDIECODE_ENVIRONMENT", "development"),
                           workspace=[identity.st_dev, identity.st_ino], flags=flags,
                           prompt=prompt, timeout=args.timeout or 3600,
                           idle=args.idle_timeout, retries=args.retries or 0, delay=args.after or 0))
    now = time.time()
    with database() as db:
        cur = db.execute("""INSERT INTO jobs(status,cwd,created,updated,available,submission,spec)
                            VALUES('queued',?,?,?,?,?,?) ON CONFLICT(submission) DO NOTHING""",
                         (cwd, now, now, now + (args.after or 0), args.idempotency_key, spec))
        if not cur.rowcount:
            existing = db.execute("SELECT * FROM jobs WHERE submission=?", (args.idempotency_key,)).fetchone()
            if existing["spec"] != spec:
                raise ValueError("idempotency key already used for a different job")
            _show(existing)
            if existing["status"] == "queued" and not args.enqueue_only:
                _launch(existing["id"])
            return
        _show(_get(db, cur.lastrowid))
        if not args.enqueue_only:
            _launch(cur.lastrowid)


@contextlib.contextmanager
def _lease(job):
    with (_root() / f"{job}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield lock


def _verify_workspace(path, expected):
    root = Path(path)
    info = root.stat()
    if root.resolve(strict=True) != root or [info.st_dev, info.st_ino] != expected:
        raise PermissionError("queued workspace has moved or been replaced")


def _agent(supervisor, expected):
    # Cancel if the queue supervisor disappears, even during model inference.
    def watch():
        while os.getppid() == supervisor:
            time.sleep(0.2)
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(4)
        os._exit(130)

    signal.signal(signal.SIGINT, signal.default_int_handler)
    _verify_workspace(os.environ["INDIECODE_CWD"], expected)
    _verify_workspace(os.getcwd(), expected)
    if os.getppid() != supervisor:
        raise SystemExit(130)
    threading.Thread(target=watch, daemon=True).start()
    from . import main
    main()


def _logged_session(job, attempt):
    try:
        with (_root() / str(job) / f"{attempt}.jsonl").open("rb") as stream:
            for line in stream:
                if stream.tell() > 1024 * 1024:
                    break
                event = json.loads(line)
                if event.get("type") == "session" and isinstance(event.get("session_id"), str):
                    return event["session_id"]
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _recover(db):
    for row in db.execute("SELECT id,attempt FROM jobs WHERE status IN ('running','cancelling')").fetchall():
        with _lease(row["id"]) as lock:
            if lock:
                session = _logged_session(row["id"], row["attempt"])
                db.execute("""UPDATE jobs SET session=coalesce(session,?),status=CASE status WHEN 'cancelling' THEN 'cancelled'
                              ELSE 'interrupted' END,detail='worker exited',updated=?
                              WHERE id=? AND status IN ('running','cancelling')""", (session, time.time(), row["id"]))


def _stop(proc):
    for sig, delay in ((signal.SIGINT, 3), (signal.SIGKILL, 5)):
        if proc.poll() is not None:
            break
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, sig)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(delay)


def _trace(job, attempt, start, status):
    # OTLP/JSON file exporter. Trace identifiers contain no host or prompt data.
    span = {"traceId": os.urandom(16).hex(), "spanId": os.urandom(8).hex(),
            "name": "indiecode.job", "kind": 1, "startTimeUnixNano": str(start),
            "endTimeUnixNano": str(time.time_ns()), "status": {"code": 1 if status == "done" else 2},
            "attributes": [{"key": "job." + k, "value": {"stringValue": str(v)}}
                           for k, v in dict(id=job, attempt=attempt, status=status).items()]}
    return {"resourceSpans": [{"scopeSpans": [{"scope": {"name": "indiecode"}, "spans": [span]}]}]}


def _attempt(db, row, spec, lock):
    job, attempt = row["id"], row["attempt"]
    folder = _root() / str(job)
    ensure_private_directory(folder)
    log = folder / f"{attempt}.jsonl"
    _verify_workspace(row["cwd"], spec["workspace"])
    flags = list(spec["flags"])
    prompt = spec["prompt"]
    if row["session"]:
        flags.append("--resume=" + row["session"])
        prompt = ("The last attempt stopped. Inspect current state before continuing. "
                  "Avoid repeating completed actions. Original goal follows.\n" + prompt)
    start = time.time_ns()
    last = began = time.monotonic()
    status, detail = None, None
    with tempfile.TemporaryFile() as inp, log.open("xb") as out, log.open("rb") as events:
        os.fchmod(out.fileno(), 0o600)
        inp.write(prompt.encode())
        inp.seek(0)
        proc = subprocess.Popen([*_python(f"from indiecode.jobs import _agent; _agent({os.getpid()}, {spec['workspace']!r})"), *flags],
                                cwd=row["cwd"], stdin=inp, stdout=out, stderr=subprocess.DEVNULL,
                                env={**os.environ, "INDIECODE_HOME": str(STATE.HARNESS_HOME.resolve()),
                                     "INDIECODE_JOB_WORKER": "1", "INDIECODE_CWD": row["cwd"],
                                     "INDIECODE_ENVIRONMENT": spec["environment"]},
                                start_new_session=True, pass_fds=(lock.fileno(),))
        try:
            offset = 0
            while True:
                rc = proc.poll()
                size = os.fstat(out.fileno()).st_size
                now = time.monotonic()
                if size > 64 * 1024 * 1024:
                    status, detail = "failed", "job log exceeded 64 MiB"
                    break
                if offset != size:
                    last, offset = now, size
                    while events.tell() < size:
                        pos = events.tell()
                        line = events.readline(size - pos)
                        if not line.endswith(b"\n"):
                            events.seek(pos)
                            break
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        if event.get("type") == "session":
                            db.execute("UPDATE jobs SET session=? WHERE id=?", (event["session_id"], job))
                        elif event.get("type") == "error":
                            detail = event.get("reason")
                if rc is not None:
                    status = "done" if rc == 0 else "failed"
                    break
                if _get(db, job)["status"] == "cancelling":
                    status = "cancelled"
                elif now - began >= spec["timeout"]:
                    status = "timed_out"
                elif spec["idle"] and now - last >= spec["idle"]:
                    status = "stalled"
                if status:
                    break
                time.sleep(0.15)
        finally:
            _stop(proc)
    write_private_json(folder / f"{attempt}.otlp.json", _trace(job, attempt, start, status))
    return status, proc.returncode, detail


def run(job):
    with database() as db:
        while True:
            row = _get(db, job)
            if row["status"] != "queued":
                return
            remaining = row["available"] - time.time()
            if remaining > 0:
                time.sleep(min(remaining, 1))
                continue
            with _lease(job) as lock:
                if not lock:
                    return
                if not db.execute("""UPDATE jobs SET status='running',attempt=attempt+1,updated=?
                                   WHERE id=? AND status='queued' AND available<=?""",
                                  (time.time(), job, time.time())).rowcount:
                    return
                row = _get(db, job)
                spec = json.loads(row["spec"])
                try:
                    if "--plan" not in spec["flags"] and STATE.PERMISSIONS.get("mode", STATE.MODE) == "yolo":
                        raise PermissionError("background jobs cannot use yolo mode")
                    status, code, detail = _attempt(db, row, spec, lock)
                except Exception as exc:
                    status, code, detail = "failed", 1, _redact(exc)[:500]
                if status == "failed" and code == 1 and row["attempt"] <= spec["retries"]:
                    status = "queued"
                now = time.time()
                db.execute("""UPDATE jobs SET status=CASE WHEN status='cancelling' THEN 'cancelled' ELSE ? END,
                            updated=?,available=?,exit_code=?,detail=? WHERE id=?""",
                           (status, now, now + 2 ** min(row["attempt"], 5) if status == "queued" else now,
                            code, detail, job))
            if status != "queued":
                return


def _follow(db, job):
    attempt, offset = 0, 0
    while True:
        _recover(db)
        row = _get(db, job)
        if row["attempt"] != attempt:
            attempt, offset = row["attempt"], 0
        path = _root() / str(job) / f"{attempt}.jsonl"
        if path.exists():
            with path.open("rb") as f:
                f.seek(offset)
                for line in f:
                    if not line.endswith(b"\n"):
                        break
                    offset += len(line)
                    sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
        if row["status"] not in ACTIVE:
            _show(row)
            return 0 if row["status"] == "done" else 1
        time.sleep(0.25)


def cli(argv):
    parser = argparse.ArgumentParser(prog="ic jobs", description=__doc__)
    parser.add_argument("action", choices=("list", "show", "artifacts", "cancel", "resume", "follow", "work"),
                        nargs="?", default="list")
    parser.add_argument("id", nargs="?", type=int)
    parser.add_argument("--once", action="store_true", help="run at most one due job in work mode")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    STATE.JSON_MODE = args.json
    if (args.action in ("list", "work")) != (args.id is None) or args.once and args.action != "work":
        parser.error("supply an ID for show, artifacts, cancel, resume and follow. --once requires work")
    with database() as db:
        _recover(db)
        if args.action == "list":
            for row in db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 100"):
                _show(row)
            return 0
        if args.action == "work":
            while True:
                _recover(db)
                row = db.execute("SELECT id FROM jobs WHERE status='queued' AND available<=? ORDER BY available LIMIT 1",
                                 (time.time(),)).fetchone()
                if row:
                    run(row["id"])
                if args.once:
                    return 0
                time.sleep(1)
        job = args.id
        row = _get(db, job)
        if args.action == "follow":
            return _follow(db, job)
        if args.action == "artifacts":
            for path in sorted((_root() / str(job)).glob("*")):
                if not path.is_file() or path.is_symlink():
                    continue
                digest = hashlib.sha256()
                with path.open("rb") as f:
                    for chunk in iter(lambda: f.read(65536), b""):
                        digest.update(chunk)
                if args.json:
                    _emit({"type": "artifact", "path": str(path), "sha256": digest.hexdigest()})
                else:
                    print(digest.hexdigest(), path)
            return 0
        if args.action == "cancel":
            db.execute("""UPDATE jobs SET status=CASE WHEN status='queued' THEN 'cancelled' ELSE 'cancelling' END,
                        updated=? WHERE id=? AND status IN ('queued','running')""", (time.time(), job))
        elif args.action == "resume":
            now = time.time()
            if not db.execute("""UPDATE jobs SET status='queued',updated=?,available=?,exit_code=NULL,detail=NULL
                               WHERE id=? AND status IN ('failed','cancelled','interrupted','timed_out','stalled')""",
                              (now, now, job)).rowcount:
                raise ValueError("only unsuccessful jobs can be resumed")
            _launch(job)
        _show(_get(db, job))
    return 0
