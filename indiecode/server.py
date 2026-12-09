#!/usr/bin/env python3
"""
indiecode server — headless agent platform (indiecode.ai).

Stdlib-only HTTP server exposing the full agent runtime over a REST + SSE API.
Each run executes in an isolated worker subprocess (`--worker`) so concurrent
runs have zero shared global state or environment/secret leakage.

Usage:
  ic --serve --port 8080 --host 0.0.0.0 --api-key-file ~/.indiecode/api_keys
  ic --serve --port 8080 --host 127.0.0.1  # local-only, no auth

API:
  POST   /v1/runs                    Create a run
  GET    /v1/runs                    List runs
  GET    /v1/runs/{id}               Get run status + result
  GET    /v1/runs/{id}/events        SSE stream of live events
  POST   /v1/runs/{id}/abort         Cancel a running job
  POST   /v1/runs/{id}/steer         Send mid-turn steering message
  GET    /v1/runs/{id}/diff          Get git diff of changes
  POST   /v1/runs/{id}/rewind        Rewind to a checkpoint
  GET    /v1/sessions                List sessions
  GET    /v1/sessions/{id}           Get session messages
  POST   /v1/sessions/{id}/resume    Resume a session
  GET    /v1/models                  List available models/providers
  GET    /v1/health                  Health check
  GET    /v1/metrics                 Prometheus-style metrics
"""

import argparse
import hashlib
import hmac
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Ensure package root is importable when executed directly as a script.
_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))
import indiecode as h


# ---------------------------------------------------------------- run registry

class Run:
    """A single agent run (one-shot or session-resume)."""
    def __init__(self, run_id: str, prompt: str, cwd: str, model: str | None = None,
                 mode: str = "edit", effort: str = "", codemode: str = "on",
                 timeout: int = 600, max_rounds: int = 60,
                 callbacks: dict | None = None, env: dict | None = None,
                 secrets: dict | None = None, resources: dict | None = None,
                 sandbox: dict | None = None, session_id: str | None = None):
        self.id = run_id
        self.prompt = prompt
        self.cwd = cwd or os.getcwd()
        self.model = model
        self.mode = mode
        self.effort = effort
        self.codemode = codemode
        self.timeout = timeout
        self.max_rounds = max_rounds
        self.callbacks = callbacks or {}
        self.env = env or {}
        self.secrets = secrets or {}
        self.resources = resources or {}
        self.sandbox = sandbox or {}
        self.session_id = session_id
        self.status = "pending"  # pending | running | done | failed | aborted
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.started_at = None
        self.finished_at = None
        self.result = None
        self.error = None
        self.cost_usd = 0.0
        self.tokens_used = 0
        self._event_seq = 0
        self.events: deque[tuple[int, dict]] = deque(maxlen=500)  # bounded SSE ring buffer
        self.event_queue = queue.Queue()
        self._subscribers: list[queue.Queue] = []  # per-subscriber SSE fan-out
        self.abort_event = threading.Event()
        self.steering_queue: queue.Queue = queue.Queue()
        self.session = None
        self._proc = None  # live worker subprocess while running
        self._stdin_lock = threading.Lock()
        self.worker_thread = None
        self._lock = threading.Lock()

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "id": self.id,
                "status": self.status,
                "prompt": self.prompt,
                "cwd": self.cwd,
                "model": self.model,
                "mode": self.mode,
                "effort": self.effort,
                "codemode": self.codemode,
                "timeout": self.timeout,
                "max_rounds": self.max_rounds,
                "session_id": self.session_id,
                "created_at": self.created_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "result": self.result,
                "error": self.error,
                "cost_usd": self.cost_usd,
                "tokens_used": self.tokens_used,
                "events_url": f"/v1/runs/{self.id}/events",
                "result_url": f"/v1/runs/{self.id}/result",
            }

    def emit(self, event: dict):
        with self._lock:
            self._event_seq += 1
            item = (self._event_seq, event)
            self.events.append(item)
            for q in self._subscribers:
                q.put(item)
        self.event_queue.put(event)

    def send_steer(self, message: str):
        """Deliver a steering message immediately to the live worker, or queue it."""
        with self._stdin_lock:
            proc = self._proc
            if proc is not None and proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write(json.dumps({"type": "steer", "message": message}) + "\n")
                    proc.stdin.flush()
                    return
                except (OSError, ValueError):
                    pass
        self.steering_queue.put(message)

    def flush_steering(self, proc):
        """Flush any steering messages queued before the worker started."""
        with self._stdin_lock:
            while True:
                try:
                    steer = self.steering_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    proc.stdin.write(json.dumps({"type": "steer", "message": steer}) + "\n")
                    proc.stdin.flush()
                except (OSError, ValueError):
                    break

    def request_abort(self):
        """Signal abort immediately without blocking the HTTP handler."""
        self.abort_event.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            threading.Thread(target=_terminate_proc, args=(proc,), daemon=True).start()


class RunRegistry:
    """Thread-safe registry of all runs with bounded concurrency."""
    def __init__(self, max_concurrent: int = 4):
        self._max_concurrent = max(1, int(max_concurrent))
        self._runs: dict[str, Run] = {}
        self._lock = threading.Lock()
        self._semaphore = threading.Semaphore(self._max_concurrent)
        self._queue: queue.Queue = queue.Queue()
        self._workers_started = False

    def create(self, **kwargs) -> Run:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        run = Run(run_id, **kwargs)
        with self._lock:
            self._runs[run_id] = run
            start_workers = not self._workers_started
            if start_workers:
                self._workers_started = True
        self._queue.put(run)
        if start_workers:
            self._start_workers()
        return run

    def _start_workers(self):
        for _ in range(self._max_concurrent):
            t = threading.Thread(target=self._worker_loop, daemon=True)
            t.start()

    def _worker_loop(self):
        while True:
            run = self._queue.get()
            with self._semaphore:
                _run_worker(run)

    def get(self, run_id: str) -> Run | None:
        with self._lock:
            return self._runs.get(run_id)

    def list(self, status: str | None = None, limit: int = 50) -> list:
        with self._lock:
            runs = list(self._runs.values())
        if status:
            runs = [r for r in runs if r.status == status]
        runs.sort(key=lambda r: r.created_at, reverse=True)
        return runs[:limit]

    def count_by_status(self) -> dict:
        with self._lock:
            counts = {}
            for r in self._runs.values():
                counts[r.status] = counts.get(r.status, 0) + 1
            return counts

    def queue_size(self) -> int:
        return self._queue.qsize()


REGISTRY = RunRegistry(max_concurrent=int(os.environ.get("INDIECODE_MAX_CONCURRENT", "4")))


# ---------------------------------------------------------------- worker
#
# Each run executes in an ISOLATED subprocess (`--worker`), not a shared thread.
# The harness keeps per-process globals (CWD, MODE, CODEMODE, env), so running
# concurrently in-process would race global mutations and leak per-run secrets.
# Subprocess isolation gives true parallelism with zero shared state: config
# goes in via env vars, events stream back as JSONL on stdout, steering goes in
# as JSON lines on stdin, and abort sends SIGTERM (clean checkpoint + close).

def _worker_cmd() -> list[str]:
    """Resolve the command to launch an isolated `--worker` subprocess.

    Works whether the server was started from the source package tree or from
    inside the bundled `harness.py` zipapp."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if parent.is_file() and parent.suffix in (".py", ".pyz"):
            return [sys.executable, str(parent), "--worker"]
    return [sys.executable, "-m", "indiecode", "--worker"]


def _worker_env(run: Run) -> dict:
    """Build the subprocess environment for one run (fully isolated copy)."""
    env = dict(os.environ)
    pkg_root = str(_PKG_ROOT)
    if _PKG_ROOT.is_dir():
        existing_pypath = env.get("PYTHONPATH", "")
        parts = [p for p in existing_pypath.split(os.pathsep) if p]
        if pkg_root not in parts:
            env["PYTHONPATH"] = os.pathsep.join([pkg_root] + parts)

    # Propagate server-level harness configuration unless explicitly overridden
    # by per-run env/secrets below.
    env["INDIECODE_HOME"] = str(h.HARNESS_HOME)
    if h.BASE_URL:
        env.setdefault("INDIECODE_BASE_URL", h.BASE_URL)
    if h.API_KEY:
        env.setdefault("INDIECODE_API_KEY", h.API_KEY)
    if h.MODEL:
        env.setdefault("INDIECODE_MODEL", h.MODEL)

    env["INDIECODE_CWD"] = str(Path(run.cwd).resolve())
    env["INDIECODE_WORKER_PROMPT"] = run.prompt
    env["INDIECODE_MODE"] = run.mode
    env["INDIECODE_CODEMODE"] = run.codemode
    if run.model:
        env["INDIECODE_MODEL"] = run.model
    if run.effort:
        env["INDIECODE_EFFORT"] = run.effort
    if run.max_rounds:
        env["INDIECODE_MAX_ROUNDS"] = str(run.max_rounds)
    if run.session_id:
        env["INDIECODE_WORKER_SESSION"] = run.session_id
    else:
        env.pop("INDIECODE_WORKER_SESSION", None)

    # Per-run env/secrets live ONLY in this child process's environment.
    for k, v in {**run.env, **run.secrets}.items():
        env[k] = str(v)
    return env


def _drain_stderr(stream, chunks: list[str], limit: int = 8192):
    """Read worker stderr continuously so a verbose worker cannot deadlock on pipe."""
    total = 0
    try:
        for line in stream:
            if total < limit:
                chunks.append(line)
                total += len(line)
    except (OSError, ValueError):
        pass


def _run_worker(run: Run):
    """Execute a run in an isolated `--worker` subprocess."""
    if run.abort_event.is_set():
        run.status = "aborted"
        run.finished_at = datetime.now(timezone.utc).isoformat()
        run.emit({"type": "run_aborted", "run_id": run.id, "timestamp": run.finished_at})
        return

    run.status = "running"
    run.started_at = datetime.now(timezone.utc).isoformat()
    run.emit({"type": "run_started", "run_id": run.id, "timestamp": run.started_at})

    proc = None
    timer = None
    stderr_chunks: list[str] = []
    stderr_thread = None
    try:
        proc = subprocess.Popen(
            _worker_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_worker_env(run),
            start_new_session=True,
        )
        run._proc = proc
        stderr_thread = threading.Thread(
            target=_drain_stderr, args=(proc.stderr, stderr_chunks), daemon=True
        )
        stderr_thread.start()

        # Flush any steering messages sent while the run was queued.
        run.flush_steering(proc)

        # If abort was requested right around spawn, terminate immediately.
        if run.abort_event.is_set():
            threading.Thread(target=_terminate_proc, args=(proc,), daemon=True).start()

        # Timeout: SIGTERM the worker (graceful abort), then SIGKILL if stuck.
        if run.timeout and run.timeout > 0:
            def _timeout_abort():
                run.emit({"type": "timeout", "run_id": run.id, "seconds": run.timeout})
                _terminate_proc(proc)
            timer = threading.Timer(run.timeout, _timeout_abort)
            timer.daemon = True
            timer.start()

        # Pump stdout JSONL events until the worker exits.
        aborted = False
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            etype = event.get("type")
            with run._lock:
                if etype == "session" and event.get("session_id"):
                    run.session_id = event["session_id"]
                elif etype == "usage":
                    run.tokens_used = event.get("total_tokens", run.tokens_used)
                    cost = event.get("cost_usd")
                    if cost is not None:
                        run.cost_usd = float(cost)
                elif etype == "done":
                    run.result = event.get("result") or ""
                elif etype == "error":
                    run.error = event.get("error") or "worker error"
                elif etype == "aborted":
                    aborted = True
            run.emit(event)
            run.flush_steering(proc)

        rc = proc.wait()
        if timer is not None:
            timer.cancel()
        if stderr_thread is not None:
            stderr_thread.join(timeout=1.0)

        with run._lock:
            if aborted or rc == 130 or run.abort_event.is_set():
                run.status = "aborted"
            elif rc == 0 and run.error is None:
                run.status = "done"
            else:
                run.status = "failed"
                if not run.error:
                    err_tail = "".join(stderr_chunks).strip()
                    run.error = (
                        f"worker exited with code {rc}: {err_tail[-500:]}"
                        if err_tail else f"worker exited with code {rc}"
                    )
            run.finished_at = datetime.now(timezone.utc).isoformat()
            final_status = run.status
            final_result = run.result
            final_error = run.error
            finished_at = run.finished_at

        run.emit({
            "type": f"run_{final_status}",
            "run_id": run.id,
            "result": final_result,
            "error": final_error,
            "timestamp": finished_at,
        })

        # Auto-commit if requested (runs in the parent; git only)
        if final_status == "done" and run.sandbox.get("commit"):
            _auto_commit(run)

        # Callbacks
        if run.callbacks.get("on_complete"):
            _send_callback(run.callbacks["on_complete"], run.to_dict(),
                           secret=run.callbacks.get("secret"))

    except Exception as e:
        with run._lock:
            run.status = "failed"
            run.error = f"{type(e).__name__}: {e}"
            run.finished_at = datetime.now(timezone.utc).isoformat()
            err = run.error
            finished_at = run.finished_at
        run.emit({"type": "run_failed", "run_id": run.id, "error": err,
                  "timestamp": finished_at})
    finally:
        if timer is not None:
            timer.cancel()
        if proc is not None and proc.poll() is None:
            _terminate_proc(proc)
        if proc is not None:
            for s in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if s is not None:
                        s.close()
                except OSError:
                    pass
        run._proc = None


def _terminate_proc(proc):
    """SIGTERM the worker's process group, then SIGKILL after a grace period.
    SIGTERM maps to the worker's abort event, so it finishes the turn cleanly
    (checkpoint + session close) before exiting 130."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.1)
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def _auto_commit(run: Run):
    """Auto-commit changes in the run's working directory."""
    try:
        r = subprocess.run(["git", "status", "--porcelain"], cwd=run.cwd,
                           capture_output=True, text=True, timeout=30)
        if not r.stdout.strip():
            return
        subprocess.run(["git", "add", "-A"], cwd=run.cwd, check=True, timeout=30)
        msg = f"indiecode: {run.prompt[:60]}"
        subprocess.run(["git", "commit", "-m", msg], cwd=run.cwd, check=True, timeout=30)
        run.emit({"type": "committed", "run_id": run.id, "message": msg})
        if run.sandbox.get("push"):
            subprocess.run(["git", "push"], cwd=run.cwd, check=True, timeout=60)
            run.emit({"type": "pushed", "run_id": run.id})
    except Exception as e:
        run.emit({"type": "commit_failed", "run_id": run.id, "error": str(e)})


def _send_callback(url: str, payload: dict, secret: str | None = None):
    """Fire-and-forget webhook callback with optional HMAC-SHA256 signature."""
    import urllib.request
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if secret:
        sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        headers["X-Indiecode-Signature"] = f"sha256={sig}"
    try:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass


# ---------------------------------------------------------------- HTTP handlers

class APIHandler(BaseHTTPRequestHandler):
    """REST + SSE API handler."""

    # Auth
    API_KEYS: set = set()
    AUTH_ENABLED = False

    def log_message(self, format, *args):
        pass

    def _check_auth(self) -> bool:
        if not self.AUTH_ENABLED:
            return True
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:]
            return any(hmac.compare_digest(token, k) for k in self.API_KEYS)
        return False

    def _send_json(self, data: dict, status: int = 200):
        body = json.dumps(data, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, message: str, status: int = 400):
        self._send_json({"error": message}, status)

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            raise ValueError("invalid Content-Length")
        if length < 0:
            raise ValueError("invalid Content-Length")
        if length > 10 * 1024 * 1024:  # 10 MB cap
            raise ValueError("request body too large")
        body = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(body)
        except json.JSONDecodeError as e:
            raise ValueError(f"invalid JSON: {e}")
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self):
        if not self._check_auth():
            self._send_error("unauthorized", 401)
            return

        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/v1/health":
            self._send_json({"status": "ok", "version": h.__version__})
            return

        if path == "/v1/metrics":
            counts = REGISTRY.count_by_status()
            lines = [
                "# HELP indiecode_runs_total Total number of runs by status",
                "# TYPE indiecode_runs_total gauge",
            ]
            for status, count in counts.items():
                lines.append(f'indiecode_runs_total{{status="{status}"}} {count}')
            body = "\n".join(lines).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/v1/models":
            if not h.PROVIDERS:
                h.load_providers()
            models = []
            for name, cfg in h.PROVIDERS.items():
                models.append({
                    "provider": name,
                    "base_url": cfg.get("base_url"),
                    "model": cfg.get("model"),
                    "has_key": bool(
                        cfg.get("api_key")
                        or cfg.get("api_key_command")
                        or os.environ.get(cfg.get("api_key_env", ""))
                    ),
                })
            self._send_json({"models": models})
            return

        if path == "/v1/runs":
            status = query.get("status", [None])[0]
            try:
                limit = int(query.get("limit", [50])[0])
            except ValueError:
                self._send_error("invalid limit", 400)
                return
            runs = REGISTRY.list(status=status, limit=limit)
            self._send_json({"runs": [r.to_dict() for r in runs]})
            return

        if path.startswith("/v1/runs/"):
            parts = path.split("/")
            if len(parts) < 4 or not parts[3]:
                self._send_error("not found", 404)
                return
            run_id = parts[3]
            run = REGISTRY.get(run_id)
            if not run:
                self._send_error("run not found", 404)
                return

            if len(parts) == 4:
                self._send_json(run.to_dict())
                return

            if parts[4] == "events":
                raw_last = self.headers.get("Last-Event-ID") or query.get("last_event_id", [""])[0]
                try:
                    last_id = int(str(raw_last).strip()) if str(raw_last).strip() else 0
                except ValueError:
                    last_id = 0
                self._stream_events(run, last_event_id=last_id)
                return

            if parts[4] == "result":
                self._send_json({"id": run.id, "result": run.result, "error": run.error})
                return

            if parts[4] == "diff":
                diff = self._get_run_diff(run)
                self._send_json({"id": run.id, "diff": diff})
                return

        if path == "/v1/sessions":
            sessions = h.list_sessions()
            self._send_json({"sessions": [{"id": p.stem, "path": str(p),
                                           "mtime": p.stat().st_mtime} for p in sessions[-50:]]})
            return

        if path.startswith("/v1/sessions/"):
            parts = path.split("/")
            if len(parts) < 4 or not parts[3]:
                self._send_error("not found", 404)
                return
            session_id = parts[3]
            path_obj = h.find_session(session_id)
            if not path_obj:
                self._send_error("session not found", 404)
                return
            messages = h.load_session(path_obj)
            self._send_json({"id": session_id, "messages": messages})
            return

        self._send_error("not found", 404)

    def do_POST(self):
        if not self._check_auth():
            self._send_error("unauthorized", 401)
            return

        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/v1/runs":
            try:
                data = self._read_json()
                prompt = data.get("prompt")
                if not isinstance(prompt, str) or not prompt.strip():
                    raise ValueError("prompt required")
                run = REGISTRY.create(
                    prompt=prompt,
                    cwd=data.get("cwd") or os.getcwd(),
                    model=data.get("model"),
                    mode=data.get("mode") or "edit",
                    effort=data.get("effort") or "",
                    codemode=data.get("codemode") or "on",
                    timeout=data.get("timeout") if data.get("timeout") is not None else 600,
                    max_rounds=data.get("max_rounds") if data.get("max_rounds") is not None else 60,
                    callbacks=data.get("callbacks"),
                    env=data.get("env"),
                    secrets=data.get("secrets"),
                    resources=data.get("resources"),
                    sandbox=data.get("sandbox"),
                    session_id=data.get("session_id"),
                )
                self._send_json(run.to_dict(), 201)
            except Exception as e:
                self._send_error(f"{type(e).__name__}: {e}", 400)
            return

        if path.startswith("/v1/runs/"):
            parts = path.split("/")
            if len(parts) < 4 or not parts[3]:
                self._send_error("not found", 404)
                return
            run_id = parts[3]
            run = REGISTRY.get(run_id)
            if not run:
                self._send_error("run not found", 404)
                return
            if len(parts) < 5 or not parts[4]:
                self._send_error("method not allowed", 405)
                return

            if parts[4] == "abort":
                run.request_abort()
                self._send_json({"id": run.id, "status": "aborting"})
                return

            if parts[4] == "steer":
                try:
                    data = self._read_json()
                except ValueError as e:
                    self._send_error(str(e), 400)
                    return
                message = data.get("message", "")
                if not isinstance(message, str) or not message:
                    self._send_error("message required", 400)
                    return
                run.send_steer(message)
                self._send_json({"id": run.id, "steered": True})
                return

            if parts[4] == "rewind":
                try:
                    data = self._read_json()
                except ValueError as e:
                    self._send_error(str(e), 400)
                    return
                checkpoint = str(data.get("checkpoint") or "latest")
                stem = run.session_id or ""
                refs = h.ckpt_refs(stem, cwd=run.cwd) if stem else []
                if not refs:
                    self._send_error("no checkpoints for this session", 400)
                    return
                if checkpoint == "latest":
                    ref = refs[-1]
                elif checkpoint.isdigit():
                    idx = int(checkpoint)
                    if not (1 <= idx <= len(refs)):
                        self._send_error(f"checkpoint #{idx} out of range", 400)
                        return
                    ref = refs[idx - 1]
                else:
                    ref = checkpoint
                result = h.git_rewind(ref, cwd=run.cwd)
                self._send_json({"id": run.id, "rewound": result})
                return

        if path.startswith("/v1/sessions/"):
            parts = path.split("/")
            if len(parts) < 4 or not parts[3]:
                self._send_error("not found", 404)
                return
            session_id = parts[3]
            if len(parts) < 5 or not parts[4]:
                self._send_error("method not allowed", 405)
                return
            if parts[4] == "resume":
                try:
                    data = self._read_json()
                except ValueError as e:
                    self._send_error(str(e), 400)
                    return
                prompt = data.get("prompt", "")
                if not isinstance(prompt, str) or not prompt.strip():
                    self._send_error("prompt required", 400)
                    return
                run = REGISTRY.create(
                    prompt=prompt,
                    cwd=data.get("cwd") or os.getcwd(),
                    model=data.get("model"),
                    mode=data.get("mode") or "edit",
                    session_id=session_id,
                )
                self._send_json(run.to_dict(), 201)
                return

        self._send_error("not found", 404)

    def _stream_events(self, run: Run, last_event_id: int = 0):
        """SSE stream of run events (bounded ring buffer, Last-Event-ID resume, no duplicates)."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        sub_queue: queue.Queue = queue.Queue()
        with run._lock:
            run._subscribers.append(sub_queue)
            for seq_id, event in run.events:
                if seq_id > last_event_id:
                    sub_queue.put((seq_id, event))

        try:
            while True:
                while True:
                    try:
                        seq_id, event = sub_queue.get_nowait()
                    except queue.Empty:
                        break
                    self._write_sse(event, event_id=seq_id)
                if run.status not in ("pending", "running"):
                    break
                try:
                    seq_id, event = sub_queue.get(timeout=1.0)
                    self._write_sse(event, event_id=seq_id)
                except queue.Empty:
                    self._write_sse({"type": "ping", "timestamp": datetime.now(timezone.utc).isoformat()})

            # Drain any final events emitted right as status transitioned.
            while True:
                try:
                    seq_id, event = sub_queue.get_nowait()
                except queue.Empty:
                    break
                self._write_sse(event, event_id=seq_id)

            self._write_sse({"type": "run_finished", "run_id": run.id, "status": run.status})
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with run._lock:
                if sub_queue in run._subscribers:
                    run._subscribers.remove(sub_queue)

    def _write_sse(self, event: dict, event_id: int | None = None):
        data = json.dumps(event)
        prefix = f"id: {event_id}\n" if event_id is not None else ""
        self.wfile.write(f"{prefix}data: {data}\n\n".encode())
        self.wfile.flush()

    def _get_run_diff(self, run: Run) -> str:
        """Get git diff for a run's working directory (vs start checkpoint)."""
        try:
            stem = run.session_id or ""
            refs = h.ckpt_refs(stem, cwd=run.cwd) if stem else []
            base = refs[0] if refs else "HEAD"
            r = subprocess.run(["git", "diff", base], cwd=run.cwd,
                               capture_output=True, text=True, timeout=30)
            u = subprocess.run(["git", "ls-files", "--others", "--exclude-standard"],
                               cwd=run.cwd, capture_output=True, text=True, timeout=30)
            untracked = u.stdout.strip()
            out = r.stdout
            if untracked:
                out += f"\n--- untracked files ---\n{untracked}\n"
            return out
        except Exception as e:
            return f"error: {e}"


# ---------------------------------------------------------------- server

def serve(host: str = "127.0.0.1", port: int = 8080, api_key_file: str | None = None):
    """Start the indiecode server."""
    if api_key_file:
        path = Path(api_key_file).expanduser()
        if not path.is_file():
            raise SystemExit(f"ERROR: API key file not found: {path}")
        keys = {k.strip() for k in path.read_text().splitlines()
                if k.strip() and not k.lstrip().startswith("#")}
        if not keys:
            raise SystemExit(f"ERROR: API key file is empty: {path}")
        APIHandler.API_KEYS = keys
        APIHandler.AUTH_ENABLED = True
        print(f"[auth: loaded {len(APIHandler.API_KEYS)} API key(s) from {path}]", flush=True)
    else:
        APIHandler.API_KEYS = set()
        APIHandler.AUTH_ENABLED = False

    if not h.PROVIDERS:
        h.load_providers()

    server = ThreadingHTTPServer((host, port), APIHandler)
    print(f"indiecode server v{h.__version__} listening on http://{host}:{port}", flush=True)
    print(f"  health: http://{host}:{port}/v1/health", flush=True)
    print(f"  runs:   http://{host}:{port}/v1/runs", flush=True)
    print(f"  models: http://{host}:{port}/v1/models", flush=True)
    if APIHandler.AUTH_ENABLED:
        print("  auth:   Bearer token required", flush=True)
    else:
        print("  auth:   disabled (local only)", flush=True)

    shutdown_started = threading.Event()

    def _shutdown(sig, frame):
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        print("\n[shutting down...]", flush=True)
        # Never call server.shutdown() directly on the serve_forever() thread
        # (it waits for serve_forever() to exit, which would deadlock).
        threading.Thread(target=server.shutdown, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def cli_main(argv=None):
    parser = argparse.ArgumentParser(description="indiecode server")
    parser.add_argument("--host", default="127.0.0.1", help="bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="bind port (default: 8080)")
    parser.add_argument("--api-key-file", help="file containing API keys (one per line)")
    args = parser.parse_args(argv)
    serve(args.host, args.port, args.api_key_file)


if __name__ == "__main__":
    cli_main()
