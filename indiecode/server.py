#!/usr/bin/env python3
"""
indiecode server — headless agent platform (indiecode.ai).

Stdlib-only HTTP server exposing the full agent runtime over a REST + SSE API.
Each run executes in its own worker process (`--worker`). Operators can require
Docker workers with workspace mounts, resource limits, and a network policy.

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
  GET    /v1/runs/{id}/result        Get the run's result or error
  GET    /v1/runs/{id}/diff          Get git diff of changes
  POST   /v1/runs/{id}/rewind        Rewind to a checkpoint
  GET    /v1/sessions                List sessions
  GET    /v1/sessions/{id}           Get session messages
  POST   /v1/sessions/{id}/resume    Resume a session
  GET    /v1/models                  List available models/providers
  GET    /v1/health                  Health check
  GET    /v1/metrics                 Prometheus-style metrics
  GET    /livez                      Public liveness probe
  GET    /readyz                     Public readiness probe
"""

import argparse
import hashlib
import hmac
import ipaddress
import json
import math
import os
import queue
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Ensure package root is importable when executed directly as a script.
_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))
import indiecode as h
from indiecode import docker_git, providers
from indiecode.sandbox import DockerSandbox, SandboxError, WORKER_HOME, WORKSPACE, _SESSION_STEM, load_sandbox
from indiecode.tools.common import ensure_private_directory
from indiecode.tools.file_ops import _open_regular


_ACTIVE_STATUSES = ("pending", "running")
_MAX_BODY_BYTES = 128 * 1024
_MAX_WORKER_LINE = 512 * 1024
_MAX_EVENT_BYTES = 64 * 1024
_EVENT_HISTORY_BYTES = 512 * 1024
_MAX_SUBSCRIBERS = 8
_MAX_STEERING_MESSAGES = 64
_MAX_DIFF_BYTES = 256 * 1024
_TERMINATION_GRACE = 5
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}(?:\.jsonl)?\Z")
_PRINCIPAL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_TOKEN_SHA256 = re.compile(r"[0-9a-fA-F]{64}\Z")


# ---------------------------------------------------------------- run registry

class Run:
    """A single agent run (one-shot or session-resume)."""
    def __init__(self, run_id: str, prompt: str, cwd: str, model: str | None = None,
                 mode: str = "edit", effort: str = "", codemode: str = "on",
                 timeout: int = 600, max_rounds: int = 60,
                 callbacks: dict | None = None, env: dict | None = None,
                 secrets: dict | None = None, session_id: str | None = None,
                 sandbox: DockerSandbox | None = None, owner: str | None = None):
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
        self.session_id = session_id
        self.sandbox = sandbox
        self.owner = owner
        self.status = "pending"  # pending | running | done | failed | aborted
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.started_at = None
        self.finished_at = None
        self.result = None
        self.error = None
        self.reason = None
        self.diff = ""
        self.diff_error = None
        self.cost_usd = 0.0
        self.tokens_used = 0
        self._event_seq = 0
        self.events: deque[tuple[int, bytes]] = deque(maxlen=500)
        self._event_bytes = 0
        self._events_ready = threading.Condition()
        self._subscribers = 0
        self.abort_event = threading.Event()
        self.steering_queue: queue.Queue = queue.Queue(maxsize=_MAX_STEERING_MESSAGES)
        self._steering_count = 0
        self._proc = None
        self._container = None
        self._termination_lock = threading.Lock()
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
                "sandbox": "docker" if self.sandbox else "process",
                "created_at": self.created_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "result": self.result,
                "error": self.error,
                "reason": self.reason,
                "cost_usd": self.cost_usd,
                "tokens_used": self.tokens_used,
                "events_url": f"/v1/runs/{self.id}/events",
                "result_url": f"/v1/runs/{self.id}/result",
            }

    def emit(self, event: dict):
        payload = json.dumps(event).encode()
        if len(payload) > _MAX_EVENT_BYTES:
            event_type = event.get("type")
            payload = json.dumps({"type": "event_truncated",
                                  "event_type": event_type[:128] if isinstance(event_type, str) else None,
                                  "bytes": len(payload)}).encode()
        with self._events_ready:
            self._event_seq += 1
            while (len(self.events) == self.events.maxlen
                   or self._event_bytes + len(payload) > _EVENT_HISTORY_BYTES):
                self._event_bytes -= len(self.events.popleft()[1])
            self.events.append((self._event_seq, payload))
            self._event_bytes += len(payload)
            self._events_ready.notify_all()

    def finish(self, status: str, error: str | None = None, reason: str | None = None):
        with self._lock, self._events_ready:
            self.status = status
            if error is not None:
                self.error = error
            if reason is not None:
                self.reason = reason
            self.finished_at = datetime.now(timezone.utc).isoformat()
            self.emit({"type": f"run_{status}", "run_id": self.id, "result": self.result,
                       "error": self.error, "reason": self.reason, "timestamp": self.finished_at})

    def send_steer(self, message: str):
        with self._lock:
            if self.status not in _ACTIVE_STATUSES or self.abort_event.is_set():
                raise RequestError("run is no longer accepting steering", 409)
            if self._steering_count >= _MAX_STEERING_MESSAGES:
                raise RequestError("steering message limit reached", 429)
            self.steering_queue.put_nowait(message)
            self._steering_count += 1

    def request_abort(self):
        """Signal abort immediately without blocking the HTTP handler."""
        with self._lock:
            if self.status not in _ACTIVE_STATUSES or self.abort_event.is_set():
                return
            self.abort_event.set()
            proc = self._proc
        if proc is not None:
            threading.Thread(target=_terminate_proc, args=(self, proc), daemon=True).start()


class RunRegistry:
    """Thread-safe registry of all runs with bounded concurrency."""
    def __init__(self, max_concurrent: int = 4, max_pending: int = 32, max_completed: int = 64,
                 *, sandbox: DockerSandbox | None = None):
        self._max_concurrent = max_concurrent
        self._max_completed = max_completed
        self.sandbox = sandbox
        self._runs: dict[str, Run] = {}
        self._completed: deque[str] = deque()
        self._finished_counts = dict.fromkeys(("done", "failed", "aborted"), 0)
        self._lock = threading.Condition()
        self._queue: queue.Queue = queue.Queue(maxsize=max_pending)
        self._inflight = 0
        self._workers_started = False
        self._draining = False

    def create(self, **kwargs) -> Run:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        sandbox = kwargs.pop("sandbox", self.sandbox)
        run = Run(run_id, **kwargs, sandbox=sandbox)
        with self._lock:
            if self._draining:
                raise RequestError("server is draining", 503)
            if run.session_id and any(r.session_id == run.session_id and r.owner == run.owner
                                      and r.status in _ACTIVE_STATUSES
                                      for r in self._runs.values()):
                raise RequestError("session already has an active run", 409)
            try:
                self._queue.put_nowait(run)
            except queue.Full:
                raise RequestError("run queue is full", 429) from None
            self._runs[run_id] = run
            self._inflight += 1
            start_workers = not self._workers_started
            if start_workers:
                self._workers_started = True
        if start_workers:
            self._start_workers()
        return run

    def _start_workers(self):
        for _ in range(self._max_concurrent):
            t = threading.Thread(target=self._worker_loop, daemon=True)
            t.start()

    def _worker_loop(self):
        while True:
            try:
                run = self._queue.get(timeout=1)
            except queue.Empty:
                with self._lock:
                    if self._draining and self._queue.empty():
                        return
                continue
            try:
                _run_worker(run)
                if run.callbacks.get("on_complete"):
                    _send_callback(run.callbacks["on_complete"], run.to_dict(),
                                   secret=run.callbacks.get("secret"))
            finally:
                run.callbacks.clear()
                with self._lock:
                    self._inflight -= 1
                    if run.status in self._finished_counts:
                        self._finished_counts[run.status] += 1
                    self._completed.append(run.id)
                    while len(self._completed) > self._max_completed:
                        self._runs.pop(self._completed.popleft(), None)
                    self._lock.notify_all()

    def is_ready(self) -> bool:
        with self._lock:
            return not self._draining

    def drain(self, timeout: int):
        with self._lock:
            self._draining = True
            for run in self._runs.values():
                if run.status == "pending":
                    run.request_abort()
            if self._lock.wait_for(lambda: self._inflight == 0, timeout=timeout):
                return
            for run in self._runs.values():
                run.request_abort()
            self._lock.wait_for(lambda: self._inflight == 0, timeout=_TERMINATION_GRACE + 3)

    def get(self, run_id: str) -> Run | None:
        with self._lock:
            return self._runs.get(run_id)

    def list(self, status: str | None = None, limit: int = 50, *, owner: str | None = None) -> list:
        with self._lock:
            runs = list(self._runs.values())
        if status:
            runs = [r for r in runs if r.status == status]
        if owner is not None:
            runs = [r for r in runs if r.owner == owner]
        runs.sort(key=lambda r: r.created_at, reverse=True)
        return runs[:limit]

    def metrics(self) -> tuple[dict, int, dict]:
        with self._lock:
            counts = {}
            for r in self._runs.values():
                counts[r.status] = counts.get(r.status, 0) + 1
            return counts, self._queue.qsize(), self._finished_counts.copy()


REGISTRY = RunRegistry()


# ---------------------------------------------------------------- worker
#
# The harness keeps per-process globals. Config goes in via environment
# variables, results stream back as JSONL, and abort signals the process group.

def _worker_cmd(model: str | None) -> list[str]:
    """Resolve the command to launch an isolated `--worker` subprocess.

    Works whether the server was started from the source package tree or from
    inside the bundled `harness.py` zipapp."""
    args = ["--worker"]
    model = model or h.ACTIVE_MODEL_OVERRIDE
    if model:
        args.append(f"--model={model}")
    if h.NO_EXTENSIONS:
        args.append("--no-extensions")
    if not h.CHECKPOINTS_ENABLED:
        args.append("--no-checkpoint")
    here = Path(__file__).resolve()
    for parent in here.parents:
        if parent.is_file() and parent.suffix in (".py", ".pyz"):
            return [sys.executable, str(parent), *args]
    launcher = f"import sys; sys.path.insert(0, {str(_PKG_ROOT)!r}); from indiecode import main; main()"
    return [sys.executable, "-c", launcher, *args]


def _worker_env(run: Run) -> dict:
    """Build the child environment without server authentication settings."""
    env = {} if run.sandbox else {
        k: v for k, v in os.environ.items()
        if not k.upper().startswith(("INDIECODE_SERVER_", "INDIECODE_WORKER_", "GIT_"))
    }
    env.update(run.env)
    env.update(run.secrets)

    if run.sandbox:
        env["HOME"] = "/tmp/home"
        env["INDIECODE_HOME"] = WORKER_HOME
        env["INDIECODE_CWD"] = run.sandbox.workdir(run.cwd)
    else:
        env["INDIECODE_HOME"] = str(Path(h.HARNESS_HOME).resolve())
        env["INDIECODE_BASE_URL"] = h.BASE_URL
        env["INDIECODE_API_KEY"] = h.API_KEY
        env["INDIECODE_MODEL"] = h.MODEL
        if h.PROVIDER_OVERRIDE:
            env["INDIECODE_PROVIDER"] = h.PROVIDER_OVERRIDE
        env["INDIECODE_CWD"] = run.cwd

    env["INDIECODE_WORKER_PROMPT"] = run.prompt
    env["INDIECODE_MODE"] = run.mode
    env["INDIECODE_CODEMODE"] = run.codemode
    if run.effort:
        env["INDIECODE_EFFORT"] = run.effort
    if run.max_rounds:
        env["INDIECODE_MAX_ROUNDS"] = str(run.max_rounds)
    if run.session_id:
        env["INDIECODE_WORKER_SESSION"] = run.session_id
    else:
        env.pop("INDIECODE_WORKER_SESSION", None)

    return env


def _sandbox_payload(run: Run, container=None) -> str:
    environment = _worker_env(run)
    name, model = providers._resolve_model_target(run.model or h.ACTIVE_MODEL_OVERRIDE)
    config = h.PROVIDERS[name]
    key_env = config.get("api_key_env")
    key = (environment.get(key_env) or os.environ.get(key_env, "")) if key_env else ""
    if not key and config.get("api_key_command"):
        raise SandboxError("Docker workers require a literal or environment provider key")
    key = key or config.get("api_key") or ""
    selected = {field: config[field] for field in (
        "base_url", "reasoning_effort", "timeout", "capabilities", "api", "max_tokens",
        "prompt_caching", "prompt_cache_ttl",
    ) if field in config}
    selected.update(model=model, api_key=key)
    if container is not None:
        container.route_provider(selected)
    environment.update(INDIECODE_API_KEY=selected["api_key"], INDIECODE_MODEL=model,
                       INDIECODE_BASE_URL=selected["base_url"], INDIECODE_PROVIDER="env")
    payload = [environment, selected]
    if run.sandbox.extensions:
        payload.append(run.sandbox.extensions)
    return json.dumps(payload) + "\n"


def _drain_stderr(stream, chunks: list[str], limit: int = 8192):
    """Read worker stderr continuously so a verbose worker cannot deadlock on pipe."""
    total = 0
    try:
        while chunk := stream.read(4096):
            if total < limit:
                chunks.append(chunk[:limit - total])
                total += len(chunk)
    except (OSError, ValueError):
        pass


def _forward_steering(run: Run, proc, setup: str | None = None):
    if setup is not None:
        try:
            proc.stdin.write(setup)
            proc.stdin.flush()
        except (OSError, ValueError):
            return
        finally:
            setup = None
    while not run.abort_event.is_set() and proc.poll() is None:
        try:
            message = run.steering_queue.get(timeout=0.2)
        except queue.Empty:
            continue
        try:
            proc.stdin.write(json.dumps({"type": "steer", "message": message}) + "\n")
            proc.stdin.flush()
        except (OSError, ValueError):
            return


def _worker_events(stream):
    while line := stream.readline(_MAX_WORKER_LINE + 1):
        if len(line) > _MAX_WORKER_LINE:
            while not line.endswith("\n") and (line := stream.readline(_MAX_WORKER_LINE + 1)):
                pass
            yield {"type": "event_truncated", "reason": "worker_line_too_large"}
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict):
            yield event


def _run_worker(run: Run):
    """Execute a run in a worker subprocess."""
    with run._lock:
        aborted_before_start = run.abort_event.is_set()
        if not aborted_before_start:
            run.status = "running"
            run.started_at = datetime.now(timezone.utc).isoformat()
    if aborted_before_start:
        run.env.clear()
        run.secrets.clear()
        run.finish("aborted")
        return
    run.emit({"type": "run_started", "run_id": run.id, "timestamp": run.started_at})

    proc = None
    timer = None
    stderr_chunks: list[str] = []
    stderr_thread = None
    steering_thread = None
    timed_out = threading.Event()
    baseline = None
    checkpoint = None
    container = None
    setup = None
    initial_session_id = run.session_id
    session_saved = False
    session_mismatch = False
    try:
        if Path(run.cwd).resolve(strict=True) != Path(run.cwd):
            raise ValueError("working directory changed before the run started")
        if run.sandbox:
            container = run._container = run.sandbox.worker(run.cwd, run.mode, run.session_id, run.timeout)
            setup = _sandbox_payload(run, container)
            proc = container.start()
        else:
            proc = subprocess.Popen(
                _worker_cmd(run.model),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=run.cwd,
                env=_worker_env(run),
                start_new_session=True,
            )
        run.env.clear()
        run.secrets.clear()
        with run._lock:
            run._proc = proc
            abort_requested = run.abort_event.is_set()
        stderr_thread = threading.Thread(
            target=_drain_stderr, args=(proc.stderr, stderr_chunks), daemon=True
        )
        stderr_thread.start()
        if abort_requested:
            threading.Thread(target=_terminate_proc, args=(run, proc), daemon=True).start()
        else:
            steering_thread = threading.Thread(target=_forward_steering, args=(run, proc, setup), daemon=True)
            steering_thread.start()
        setup = None

        def _timeout_abort():
            proc.poll()
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                return
            timed_out.set()
            run.emit({"type": "timeout", "run_id": run.id, "seconds": run.timeout})
            _terminate_proc(run, proc)
        timer = threading.Timer(run.timeout, _timeout_abort)
        timer.daemon = True
        timer.start()

        # Pump stdout JSONL events until the worker exits.
        aborted = False
        done = False
        for event in _worker_events(proc.stdout):
            etype = event.get("type")
            with run._lock:
                if etype == "session":
                    sid = event.get("session_id")
                    if run.session_id is None:
                        if isinstance(sid, str) and _SESSION_STEM.fullmatch(sid):
                            run.session_id = sid
                    elif sid != run.session_id:
                        session_mismatch = True
                elif etype == "usage":
                    tokens = event.get("total_tokens")
                    if type(tokens) is int and tokens >= 0:
                        run.tokens_used = tokens
                    cost = event.get("cost_usd")
                    if cost is not None and not isinstance(cost, bool):
                        try:
                            val = float(cost)
                        except (TypeError, ValueError):
                            pass
                        else:
                            if math.isfinite(val):
                                run.cost_usd = val
                elif etype == "done":
                    run.result = event.get("result") or ""
                    done = True
                elif etype == "error":
                    run.error = event.get("error") or "worker error"
                    run.reason = event.get("reason")
                elif etype == "aborted":
                    aborted = True
            if etype == "checkpoint":
                ref = event.get("ref")
                if container is None:
                    if (baseline is None and isinstance(ref, str)
                            and ref.startswith(f"refs/indiecode/{run.session_id}/")):
                        baseline = _resolve_checkpoint(run.cwd, ref)
                elif checkpoint is None and docker_git.is_checkpoint_ref(run.session_id, ref):
                    checkpoint = ref
            run.emit(event)

        rc = proc.wait()
        timer.cancel()
        timer.join()
        _terminate_proc(run, proc)
        if stderr_thread is not None:
            stderr_thread.join(timeout=1.0)
        if container is not None:
            if container.removal_error:
                raise SandboxError(container.removal_error)
            if session_mismatch:
                raise SandboxError("Docker worker returned a different session ID")
            container.save_session(run.session_id)
            session_saved = True
            if checkpoint and docker_git.is_checkpoint_ref(run.session_id, checkpoint):
                try:
                    artifact = docker_git.run_operation(run.sandbox, run.cwd, "diff",
                                                        run.session_id, checkpoint)
                    run.diff, run.diff_error = artifact.get("diff", ""), artifact.get("error")
                except SandboxError as error:
                    run.diff_error = str(error)
        elif baseline:
            run.diff, run.diff_error = _capture_diff(run.cwd, baseline)

        if timed_out.is_set():
            run.finish("failed", f"worker exceeded its {run.timeout}s timeout", "timeout")
        elif aborted or rc == 130 or run.abort_event.is_set():
            run.finish("aborted")
        elif session_mismatch:
            run.finish("failed", "worker returned a different session ID")
        elif rc == 0 and done and run.error is None:
            run.finish("done")
        elif run.error:
            run.finish("failed")
        elif rc == 0:
            run.finish("failed", "worker exited without sending a result")
        else:
            err_tail = "".join(stderr_chunks).strip()[-500:]
            error = f"worker exited with code {rc}"
            run.finish("failed", f"{error}: {err_tail}" if err_tail else error)
    except SandboxError as error:
        if container is not None and initial_session_id is None and not session_saved:
            with run._lock:
                run.session_id = None
        run.finish("failed", str(error), "sandbox_error")
    except Exception as e:
        if container is not None and initial_session_id is None and not session_saved:
            with run._lock:
                run.session_id = None
        run.finish("failed", f"{type(e).__name__}: {e}")
    finally:
        if timer is not None:
            timer.cancel()
            timer.join()
        if proc is not None:
            _terminate_proc(run, proc)
            if steering_thread is not None:
                steering_thread.join(timeout=1)
            for s in (proc.stdin, proc.stdout, proc.stderr):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
        with run._lock:
            run._proc = None
            run._container = None
        if container is not None:
            container.close()
        run.env.clear()
        run.secrets.clear()


def _terminate_proc(run: Run, proc):
    """Stop the process group, including children surviving the worker."""
    with run._termination_lock:
        if run._container is not None:
            run._container.remove()
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            deadline = time.monotonic() + _TERMINATION_GRACE
            while time.monotonic() < deadline:
                proc.poll()
                os.killpg(proc.pid, 0)
                time.sleep(0.1)
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            return


def _resolve_checkpoint(cwd: str, ref: str) -> str | None:
    try:
        result = _git(["rev-parse", "--verify", "--end-of-options", f"{ref}^{{tree}}"], cwd,
                      stdout=subprocess.PIPE)
        return result.stdout.decode("ascii").strip() if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _git(args: list[str], cwd: str, *, env_extra: dict | None = None,
         stdout=subprocess.DEVNULL):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(env_extra or {})
    return subprocess.run(["git", *args], cwd=cwd, env=env, stdout=stdout,
                          stderr=subprocess.DEVNULL, timeout=10)


def _capture_diff(cwd: str, baseline: str) -> tuple[str, str | None]:
    """Capture the final worktree against this turn's checkpoint with a scratch index."""
    try:
        with tempfile.TemporaryDirectory(prefix="indiecode-diff-") as tmp, tempfile.TemporaryFile() as output:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            if (_git(["read-tree", baseline], cwd, env_extra=env).returncode != 0
                    or _git(["add", "-A", "--", "."], cwd, env_extra=env).returncode != 0
                    or _git(["diff", "--cached", "--no-ext-diff", "--no-textconv", "--relative",
                             baseline, "--", "."], cwd, env_extra=env, stdout=output).returncode != 0):
                return "", "could not generate the run diff"
            output.seek(0)
            diff = output.read(_MAX_DIFF_BYTES + 1)
    except (OSError, subprocess.SubprocessError):
        return "", "could not generate the run diff"
    if len(diff) > _MAX_DIFF_BYTES:
        return diff[:_MAX_DIFF_BYTES].decode("utf-8", "replace"), "run diff exceeded the output limit"
    return diff.decode("utf-8", "replace"), None


def _rewind_checkpoint(cwd: str, session_id: str | None, checkpoint: str) -> str:
    refs = h.ckpt_refs(session_id, cwd=cwd) if session_id else []
    if not refs:
        raise RequestError("no checkpoints for this session")
    if checkpoint == "latest":
        ref = refs[-1]
    elif checkpoint.isascii() and checkpoint.isdigit() and 1 <= int(checkpoint) <= len(refs):
        ref = refs[int(checkpoint) - 1]
    elif checkpoint in refs:
        ref = checkpoint
    else:
        raise RequestError("checkpoint does not belong to this session")
    return h.git_rewind(ref, cwd=cwd)


def _send_callback(url: str, payload: dict, secret: str | None = None):
    """Send a webhook callback with an optional HMAC-SHA256 signature."""
    import http.client
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if secret:
        sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        headers["X-Indiecode-Signature"] = f"sha256={sig}"
    try:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=10):
            pass
    except (OSError, ValueError, http.client.HTTPException):
        pass


# ---------------------------------------------------------------- HTTP handlers

class RequestError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _text(data: dict, name: str, default=None, limit: int = 4096, required: bool = False):
    value = data.get(name)
    if value is None:
        value = default
    if value is None and not required:
        return None
    if not isinstance(value, str) or "\0" in value or (required and not value.strip()):
        raise RequestError(f"{name} must be a non-empty string" if required else f"{name} must be a string")
    try:
        if len(value.encode()) > limit:
            raise RequestError(f"{name} is too long")
    except UnicodeEncodeError:
        raise RequestError(f"{name} must be valid UTF-8") from None
    return value


def _int(data: dict, name: str, default: int, maximum: int) -> int:
    value = data.get(name)
    if value is None:
        return default
    if type(value) is not int or not 1 <= value <= maximum:
        raise RequestError(f"{name} must be an integer between 1 and {maximum}")
    return value


def _environment(data: dict, name: str) -> dict:
    values = data.get(name)
    if values is None:
        return {}
    if not isinstance(values, dict) or len(values) > 32:
        raise RequestError(f"{name} must be an object with at most 32 entries")
    reserved_prefixes = ("INDIECODE_", "HARNESS_", "PYTHON", "GIT_", "LD_", "DYLD_")
    reserved_names = {"HOME", "PATH", "SHELL", "BASH_ENV", "ENV", "XDG_CONFIG_HOME"}
    for key in values:
        if len(key) > 128 or not _ENV_NAME.fullmatch(key):
            raise RequestError(f"{name} contains an invalid variable name")
        if key.upper().startswith(reserved_prefixes) or key.upper() in reserved_names:
            raise RequestError(f"{name} contains a reserved variable name")
        _text(values, key, limit=8192, required=False)
        if values[key] is None:
            raise RequestError(f"{name} values must be strings")
    return values


def _workspace(root: Path, value: str | None, *, check_repository: bool = True) -> str:
    try:
        target = (root / value).resolve(strict=True) if value else root
        if not target.is_relative_to(root) or not target.is_dir():
            raise ValueError
        if check_repository:
            repository = _git(["rev-parse", "--show-toplevel"], str(target), stdout=subprocess.PIPE)
            if repository.returncode == 0:
                repo_root = Path(os.fsdecode(repository.stdout.rstrip(b"\n"))).resolve()
                if not repo_root.is_relative_to(root):
                    raise ValueError
    except FileNotFoundError as error:
        if error.filename == "git" and target.is_dir():
            return str(target)
        raise RequestError("cwd must be an existing directory inside the workspace root") from None
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        raise RequestError("cwd must be an existing directory inside the workspace root") from None
    return str(target)


def _sessions(root: Path, sandbox: DockerSandbox | None = None) -> list[tuple[float, Path]]:
    sessions = []
    resolved_root = root.resolve()
    directory = sandbox.sessions if sandbox else Path(h.SESSION_DIR)
    for path in directory.glob("*.jsonl"):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as stream:
                header = json.loads(stream.readline(16 * 1024))
            if not isinstance(header, dict) or header.get("type") != "header":
                continue
            raw_cwd = header.get("cwd")
            if not isinstance(raw_cwd, str) or not raw_cwd.strip() or "\0" in raw_cwd:
                continue
            cwd = Path(raw_cwd)
            if not cwd.is_absolute():
                continue
            if sandbox:
                cwd = resolved_root / cwd.relative_to(WORKSPACE)
            if not cwd.resolve().is_relative_to(resolved_root):
                continue
            sessions.append((path.stat().st_mtime, path))
        except (OSError, RuntimeError, ValueError, TypeError):
            continue
    return sorted(sessions)


def _session(root: Path, ref: str, sandbox: DockerSandbox | None = None) -> Path:
    if not _SESSION_ID.fullmatch(ref):
        raise RequestError("invalid session id")
    paths = [path for _, path in _sessions(root, sandbox)]
    if ref == "latest" and paths:
        return paths[-1]
    exact = next((path for path in paths if path.name == ref or path.stem == ref), None)
    if exact is not None:
        return exact
    matches = [path for path in paths if path.stem.startswith(ref)]
    if len(matches) > 1:
        raise RequestError("ambiguous session id")
    if not matches:
        raise RequestError("session not found", 404)
    return matches[0]


def _callbacks(data: dict, hosts: set[str]) -> dict:
    values = data.get("callbacks")
    if values is None or values == {}:
        return {}
    if not isinstance(values, dict) or values.keys() - {"on_complete", "secret"}:
        raise RequestError("callbacks must contain on_complete and an optional secret")
    url = _text(values, "on_complete", limit=2048, required=True)
    secret = _text(values, "secret", limit=1024)
    try:
        parsed = urlparse(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.fragment or "\\" in url or any(c.isspace() for c in url)):
            raise ValueError
        parsed.port  # validate before accepting the callback
    except ValueError:
        raise RequestError("invalid callback URL") from None
    if parsed.hostname.lower() not in hosts:
        raise RequestError("callback host is not configured")
    return {"on_complete": url, "secret": secret}


@dataclass(frozen=True)
class AccessPrincipal:
    name: str
    digest: bytes
    role: str
    workspace: Path

    @property
    def namespace(self) -> str:
        return hashlib.sha256(self.name.encode() + b"\x00" + os.fsencode(self.workspace)).hexdigest()


def _access_principals(path: Path, workspace_root: Path) -> tuple[AccessPrincipal, ...]:
    try:
        stream, info = _open_regular(path)
        with stream:
            if info.st_mode & 0o022:
                raise ValueError
            data = stream.read(128 * 1024 + 1)
        if len(data) > 128 * 1024:
            raise ValueError
        value = json.loads(data)
    except (OSError, ValueError, RecursionError):
        raise ValueError("could not read the server access policy as a JSON object") from None
    if not isinstance(value, dict) or set(value) != {"keys"}:
        raise ValueError("server access policy must contain a keys list")
    keys = value["keys"]
    if not isinstance(keys, list) or not 1 <= len(keys) <= 256:
        raise ValueError("server access policy requires 1 to 256 keys")
    principals = []
    names, digests = set(), set()
    for index, row in enumerate(keys, 1):
        if not isinstance(row, dict) or set(row) != {"id", "sha256", "role", "workspace"}:
            raise ValueError(f"server access key {index} requires id, sha256, role and workspace")
        name, digest, role, workspace = (row[key] for key in ("id", "sha256", "role", "workspace"))
        if not isinstance(name, str) or not _PRINCIPAL_ID.fullmatch(name) or name in names:
            raise ValueError(f"server access key {index} has an invalid or duplicate id")
        if not isinstance(digest, str) or not _TOKEN_SHA256.fullmatch(digest) or digest.lower() in digests:
            raise ValueError(f"server access key {index} has an invalid or duplicate SHA-256 digest")
        if role not in ("plan", "run"):
            raise ValueError(f"server access key {index} has an invalid role")
        if (not isinstance(workspace, str) or not workspace or Path(workspace).is_absolute()
                or ".." in Path(workspace).parts):
            raise ValueError(f"server access key {index} requires a workspace-relative directory")
        try:
            scope = Path(_workspace(workspace_root, workspace, check_repository=False))
        except RequestError:
            raise ValueError(f"server access key {index} has an invalid workspace") from None
        for other in principals:
            if scope != other.workspace and (scope.is_relative_to(other.workspace) or other.workspace.is_relative_to(scope)):
                raise ValueError("distinct access workspaces must not be nested")
        names.add(name)
        digests.add(digest.lower())
        principals.append(AccessPrincipal(name, bytes.fromhex(digest), role, scope))
    return tuple(principals)


class AccessAudit:
    def __init__(self, path: Path):
        ensure_private_directory(path.parent)
        self._lock = threading.Lock()
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        self._fd = os.open(path, flags, 0o600)
        self._failed = False
        info = os.fstat(self._fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or (hasattr(os, "geteuid") and info.st_uid != os.geteuid())):
            self.close()
            raise ValueError("server audit log must be a private server-owned regular file")

    def write(self, *, principal, method, route, status):
        entry = dict(timestamp=datetime.now(timezone.utc).isoformat(), principal=principal,
                     method=method, route=route, status=status)
        payload = json.dumps(entry, separators=(",", ":")).encode() + b"\n"
        with self._lock:
            if self._fd is None:
                return
            try:
                os.write(self._fd, payload)
            except OSError:
                if not self._failed:
                    print("indiecode: could not write the server access audit log", file=sys.stderr)
                    self._failed = True

    def close(self):
        with self._lock:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None


def _audit_route(path):
    try:
        path = urlparse(path).path
    except ValueError:
        return "unknown"
    if path in {"/livez", "/readyz", "/v1/metrics", "/v1/health", "/v1/models", "/v1/runs", "/v1/sessions"}:
        return path
    parts = path.split("/")
    if len(parts) in (4, 5) and parts[1] == "v1" and parts[2] in {"runs", "sessions"} and parts[3]:
        base = f"/v1/{parts[2]}/{{id}}"
        if len(parts) == 4:
            return base
        allowed = {"events", "result", "diff", "abort", "steer", "rewind"} if parts[2] == "runs" else {"resume"}
        if parts[4] in allowed:
            return f"{base}/{parts[4]}"
    return "unknown"


class APIHandler(BaseHTTPRequestHandler):
    """REST + SSE API handler."""

    API_KEYS: set[str] = set()
    AUTH_ENABLED = False

    def setup(self):
        super().setup()
        self.connection.settimeout(15)
        self.principal = None

    @property
    def registry(self) -> RunRegistry:
        return getattr(self.server, "registry", REGISTRY)

    @property
    def workspace_root(self) -> Path:
        if self.principal:
            return self.principal.workspace
        root = getattr(self.server, "workspace_root", None)
        return root if root is not None else Path(h.CWD).resolve()

    @property
    def sandbox(self):
        if self.principal:
            return self.server.principal_sandboxes[self.principal.name]
        return self.registry.sandbox

    def _visible_run(self, run_id):
        run = self.registry.get(run_id)
        if run is None or (self.principal is not None and run.owner != self.principal.name):
            raise RequestError("run not found", 404)
        return run

    def log_message(self, format, *args):
        pass

    def log_request(self, code="-", size="-"):
        audit = getattr(self.server, "audit", None)
        if audit is not None:
            method = self.command if self.command in ("GET", "POST", "HEAD", "OPTIONS", "PUT", "DELETE", "PATCH") else "other"
            audit.write(principal=self.principal.name if self.principal else None, method=method,
                        route=_audit_route(getattr(self, "path", "")), status=code)

    def _check_auth(self) -> bool:
        self.principal = None
        if not getattr(self.server, "auth_enabled", self.AUTH_ENABLED):
            return True
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return False
        token = auth[7:].encode("latin-1")
        principals = getattr(self.server, "principals", ())
        if principals:
            digest = hashlib.sha256(token).digest()
            for principal in principals:
                if hmac.compare_digest(digest, principal.digest):
                    self.principal = principal
            return self.principal is not None
        keys = getattr(self.server, "api_keys", self.API_KEYS)
        return any(hmac.compare_digest(token, k.encode()) for k in keys)

    def _send_json(self, data: dict, status: int = 200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, message: str, status: int = 400):
        self._send_json({"error": message}, status)

    def _read_json(self) -> dict:
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) > 1:
            raise RequestError("unsupported request framing")
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            raise RequestError("invalid Content-Length") from None
        if length < 0:
            raise RequestError("invalid Content-Length")
        if length > _MAX_BODY_BYTES:
            raise RequestError("request body too large", 413)
        try:
            body = self.rfile.read(length) if length else b"{}"
        except TimeoutError:
            raise RequestError("request body timed out", 408) from None
        if length and len(body) != length:
            raise RequestError("incomplete request body")
        try:
            data = json.loads(body.decode())
        except (ValueError, RecursionError):
            raise RequestError("invalid JSON") from None
        if not isinstance(data, dict):
            raise RequestError("JSON body must be an object")
        return data

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/livez":
                self._send_json({"status": "ok"})
                return
            if parsed.path == "/readyz":
                ready = self.registry.is_ready()
                self._send_json({"status": "ready" if ready else "draining"}, 200 if ready else 503)
                return
            if not self._check_auth():
                self._send_error("unauthorized", 401)
                return
            query = parse_qs(parsed.query, max_num_fields=32)
            self._get(parsed.path, query)
        except RequestError as error:
            self._send_error(str(error), error.status)
        except ValueError:
            self._send_error("invalid request")
        except OSError:
            pass

    def _get(self, path: str, query: dict):
        if path == "/v1/health":
            self._send_json({"status": "ok", "version": h.__version__,
                             "sandbox": "docker" if self.registry.sandbox else "process"})
            return

        if path == "/v1/metrics":
            if self.principal:
                raise RequestError("server-wide metrics are unavailable to scoped keys", 403)
            counts, queue_depth, finished = self.registry.metrics()
            lines = [
                "# HELP indiecode_active_runs Runs currently executing",
                "# TYPE indiecode_active_runs gauge",
                f"indiecode_active_runs {counts.get('running', 0)}",
                "# HELP indiecode_queue_depth Runs waiting for a worker",
                "# TYPE indiecode_queue_depth gauge",
                f"indiecode_queue_depth {queue_depth}",
                "# HELP indiecode_runs_finished_total Runs finished since server startup",
                "# TYPE indiecode_runs_finished_total counter",
                *(f'indiecode_runs_finished_total{{outcome="{status}"}} {count}'
                  for status, count in finished.items()),
                "# HELP indiecode_runs_total Retained runs by status",
                "# TYPE indiecode_runs_total gauge",
            ]
            for status, count in counts.items():
                lines.append(f'indiecode_runs_total{{status="{status}"}} {count}')
            body = ("\n".join(lines) + "\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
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
                    "base_url": cfg.get("base_url") if self.principal is None else None,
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
            limit = int(query.get("limit", [50])[0])
            if not 1 <= limit <= 100:
                raise RequestError("limit must be between 1 and 100")
            runs = self.registry.list(status=status, limit=limit,
                                      owner=self.principal.name if self.principal else None)
            self._send_json({"runs": [r.to_dict() for r in runs]})
            return

        if path.startswith("/v1/runs/"):
            parts = path.split("/")
            if not parts[3] or len(parts) > 5:
                raise RequestError("not found", 404)
            run = self._visible_run(parts[3])
            action = parts[4] if len(parts) == 5 else None
            if action is None:
                self._send_json(run.to_dict())
                return
            if action == "events":
                raw_last = self.headers.get("Last-Event-ID") or query.get("last_event_id", ["0"])[0]
                try:
                    last_id = int(raw_last)
                except ValueError:
                    raise RequestError("invalid Last-Event-ID") from None
                self._stream_events(run, last_event_id=last_id)
                return
            if action == "result":
                data = run.to_dict()
                self._send_json({key: data[key] for key in ("id", "result", "error", "reason")})
                return
            if action == "diff":
                self._send_json({"id": run.id, "diff": run.diff, "error": run.diff_error})
                return

        if path == "/v1/sessions":
            sessions = _sessions(self.workspace_root, self.sandbox)
            details = [{"id": path.stem, "mtime": mtime} for mtime, path in sessions[-50:]]
            if not self.principal:
                for detail, (_, path) in zip(details, sessions[-50:]):
                    detail["path"] = str(path)
            self._send_json({"sessions": details})
            return
        if path.startswith("/v1/sessions/"):
            parts = path.split("/")
            if len(parts) != 4 or not parts[3]:
                raise RequestError("not found", 404)
            session = _session(self.workspace_root, parts[3], self.sandbox)
            try:
                messages = h.load_session(session)
            except RuntimeError:
                raise RequestError("session could not be loaded", 409) from None
            self._send_json({"id": parts[3], "messages": messages})
            return

        raise RequestError("not found", 404)

    def do_POST(self):
        try:
            if not self._check_auth():
                self._send_error("unauthorized", 401)
                return
            self._post(urlparse(self.path).path)
        except RequestError as error:
            self._send_error(str(error), error.status)
        except ValueError:
            self._send_error("invalid request")
        except OSError:
            pass

    def _create_run(self, data: dict, session_id: str | None = None):
        supported = {"prompt", "cwd", "model", "mode", "effort", "codemode", "timeout",
                     "max_rounds", "callbacks", "env", "secrets", "resources", "sandbox",
                     "session_id"}
        if data.keys() - supported:
            raise RequestError("unknown run option")
        if data.get("resources") not in (None, {}):
            raise RequestError("worker resource limits are configured by the server")
        assertion = data.get("sandbox")
        sandbox = self.sandbox
        if assertion == {"mode": "docker"}:
            if sandbox is None:
                raise RequestError("this server does not provide Docker workers", 409)
        elif assertion not in (None, {}):
            raise RequestError('sandbox must be omitted or {"mode":"docker"}')
        prompt = _text(data, "prompt", limit=64 * 1024, required=True)
        default_mode = "plan" if self.principal and self.principal.role == "plan" else "edit"
        mode = _text(data, "mode", default_mode) or default_mode
        if mode not in ("plan", "edit", "yolo"):
            raise RequestError("mode must be plan, edit, or yolo")
        if self.principal:
            if mode == "yolo" or (self.principal.role == "plan" and mode != "plan"):
                raise RequestError("run mode is outside the key's access role", 403)
            if any(data.get(name) not in (None, {}) for name in ("env", "secrets", "callbacks")):
                raise RequestError("scoped keys cannot supply environment overrides, secrets or callbacks", 403)
        codemode = _text(data, "codemode", h.CODEMODE) or "on"
        if codemode not in ("on", "only", "off"):
            raise RequestError("codemode must be on, only, or off")
        effort = _text(data, "effort", h.REASONING_EFFORT) or ""
        if effort and effort not in h.REASONING_EFFORT_LEVELS:
            raise RequestError("invalid reasoning effort")
        if session_id is not None and data.get("session_id") is not None:
            raise RequestError("session_id is already set by the route")
        session_id = session_id or _text(data, "session_id", limit=134)
        if session_id is not None:
            session_id = _session(self.workspace_root, session_id, sandbox).stem
        run = self.registry.create(
            prompt=prompt,
            cwd=_workspace(self.workspace_root, _text(data, "cwd"), check_repository=sandbox is None),
            model=_text(data, "model", limit=512) or None,
            mode=mode,
            codemode=codemode,
            effort=effort,
            timeout=_int(data, "timeout", 600, 3600),
            max_rounds=_int(data, "max_rounds", min(h.MAX_TOOL_ROUNDS, 1000), 1000),
            callbacks=_callbacks(data, getattr(self.server, "callback_hosts", set())),
            env=_environment(data, "env"),
            secrets=_environment(data, "secrets"),
            session_id=session_id,
            owner=self.principal.name if self.principal else None,
            sandbox=sandbox,
        )
        self._send_json(run.to_dict(), 201)

    def _post(self, path: str):
        if path == "/v1/runs":
            self._create_run(self._read_json())
            return

        if path.startswith("/v1/runs/"):
            parts = path.split("/")
            if not parts[3] or len(parts) > 5:
                raise RequestError("not found", 404)
            run = self._visible_run(parts[3])
            if len(parts) < 5 or not parts[4]:
                raise RequestError("method not allowed", 405)
            if parts[4] == "abort":
                run.request_abort()
                status = run.status if run.status not in _ACTIVE_STATUSES else "aborting"
                self._send_json({"id": run.id, "status": status})
                return
            if parts[4] == "steer":
                message = _text(self._read_json(), "message", required=True)
                run.send_steer(message)
                self._send_json({"id": run.id, "steered": True})
                return
            if parts[4] == "rewind":
                self._rewind(run, self._read_json())
                return

        if path.startswith("/v1/sessions/"):
            parts = path.split("/")
            if not parts[3] or len(parts) > 5:
                raise RequestError("not found", 404)
            if len(parts) < 5 or not parts[4]:
                raise RequestError("method not allowed", 405)
            if parts[4] == "resume":
                self._create_run(self._read_json(), session_id=parts[3])
                return

        raise RequestError("not found", 404)

    def _rewind(self, run: Run, data: dict):
        if self.principal and self.principal.role == "plan":
            raise RequestError("the plan access role cannot rewind a workspace", 403)
        if run.status in _ACTIVE_STATUSES:
            raise RequestError("wait for the run to finish before rewinding", 409)
        checkpoint = data.get("checkpoint")
        if type(checkpoint) is int:
            checkpoint = str(checkpoint)
        checkpoint = _text({"checkpoint": checkpoint}, "checkpoint", "latest", limit=256)
        _workspace(self.workspace_root, run.cwd, check_repository=run.sandbox is None)
        with _REWIND_LOCK:
            if run.sandbox:
                if not run.sandbox.checkpoints:
                    raise RequestError("checkpoint rewind is disabled for Docker workers", 409)
                if not run.session_id:
                    raise RequestError("no checkpoints for this session")
                try:
                    response = docker_git.run_operation(run.sandbox, run.cwd, "rewind",
                                                        run.session_id, checkpoint)
                except SandboxError as error:
                    raise RequestError(str(error), 409) from None
                if response.get("error"):
                    raise RequestError(response["error"])
                result = response["rewound"]
            else:
                result = _rewind_checkpoint(run.cwd, run.session_id, checkpoint)
        self._send_json({"id": run.id, "rewound": result}, 409 if result.startswith("ERROR:") else 200)

    def _stream_events(self, run: Run, last_event_id: int = 0):
        """Stream from the shared ring. Slow clients catch up to retained history."""
        with run._events_ready:
            if last_event_id < 0 or last_event_id > run._event_seq:
                raise RequestError("invalid Last-Event-ID")
            if run._subscribers >= _MAX_SUBSCRIBERS:
                raise RequestError("run has too many event subscribers", 429)
            run._subscribers += 1

        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            cursor = last_event_id
            while True:
                finished = False
                with run._events_ready:
                    run._events_ready.wait_for(
                        lambda: run._event_seq > cursor or run.status not in _ACTIVE_STATUSES,
                        timeout=5,
                    )
                    first = run.events[0][0] if run.events else run._event_seq + 1
                    if cursor + 1 < first:
                        outgoing = {"type": "event_gap", "after_event_id": cursor, "next_event_id": first}
                        cursor = first - 1
                        seq = None
                    elif cursor < run._event_seq:
                        seq, outgoing = run.events[cursor + 1 - first]
                        cursor = seq
                    elif run.status not in _ACTIVE_STATUSES:
                        outgoing = {"type": "run_finished", "run_id": run.id, "status": run.status}
                        seq = None
                        finished = True
                    else:
                        outgoing = {"type": "ping", "timestamp": datetime.now(timezone.utc).isoformat()}
                        seq = None
                self._write_sse(outgoing, event_id=seq)
                if finished:
                    break
        except OSError:
            pass
        finally:
            with run._events_ready:
                run._subscribers -= 1

    def _write_sse(self, event: dict | bytes, event_id: int | None = None):
        data = event if isinstance(event, bytes) else json.dumps(event).encode()
        prefix = f"id: {event_id}\n".encode() if event_id is not None else b""
        self.wfile.write(prefix + b"data: " + data + b"\n\n")
        self.wfile.flush()


_REWIND_LOCK = threading.Lock()


# ---------------------------------------------------------------- server

class _HTTPServer(ThreadingHTTPServer):
    def __init__(self, host: str, port: int, keys: set[str], workspace_root: Path,
                 registry: RunRegistry, callback_hosts: set[str], *,
                 principals: tuple[AccessPrincipal, ...] = (), audit: AccessAudit | None = None):
        self.api_keys = keys
        self.principals = principals
        self.auth_enabled = bool(keys or principals)
        self.audit = audit
        self.workspace_root = workspace_root
        self.registry = registry
        self.callback_hosts = callback_hosts
        if principals and (keys or registry.sandbox is None):
            raise ValueError("scoped keys require Docker and a separate access policy")
        self.principal_sandboxes = {
            principal.name: registry.sandbox.scoped(principal.workspace, principal.namespace)
            for principal in principals
        }
        self._connections = threading.BoundedSemaphore(64)
        if ":" in host:
            self.address_family = socket.AF_INET6
        super().__init__((host, port), APIHandler)

    def process_request(self, request, client_address):
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()

    def server_close(self):
        try:
            super().server_close()
        finally:
            if self.audit is not None:
                self.audit.close()


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _config_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
        if minimum <= value <= maximum:
            return value
    except ValueError:
        pass
    raise SystemExit(f"ERROR: {name} must be an integer between {minimum} and {maximum}")


def serve(host: str = "127.0.0.1", port: int = 8080, api_key_file: str | None = None,
          *, sandbox_mode: str | None = None, access_file: str | None = None,
          audit_log: str | None = None):
    """Start the indiecode server."""
    api_key_file = api_key_file or os.environ.get("INDIECODE_SERVER_API_KEY_FILE")
    access_file = access_file or os.environ.get("INDIECODE_SERVER_ACCESS_FILE")
    audit_log = audit_log or os.environ.get("INDIECODE_SERVER_AUDIT_LOG")
    if api_key_file and access_file:
        raise SystemExit("ERROR: configure either a legacy API key file or a scoped server access file")
    keys = set()
    if api_key_file:
        path = Path(api_key_file).expanduser()
        if not path.is_file():
            raise SystemExit(f"ERROR: API key file not found: {path}")
        try:
            keys = {k.strip() for k in path.read_text().splitlines()
                    if k.strip() and not k.lstrip().startswith("#")}
        except (OSError, UnicodeError):
            raise SystemExit(f"ERROR: could not read API key file: {path}") from None
        if not keys:
            raise SystemExit(f"ERROR: API key file is empty: {path}")
        if any(any(not 33 <= ord(c) <= 126 for c in k) for k in keys):
            raise SystemExit("ERROR: API keys must contain printable ASCII characters without spaces")
    elif not access_file and not _loopback(host):
        raise SystemExit("ERROR: a non-loopback bind requires an API key file or a server access file")

    try:
        workspace_root = Path(os.environ.get("INDIECODE_WORKSPACE_ROOT", str(h.CWD))).expanduser().resolve(strict=True)
        if not workspace_root.is_dir():
            raise ValueError
    except (OSError, RuntimeError, ValueError):
        raise SystemExit("ERROR: workspace root must be an existing directory") from None
    principals = ()
    audit = None
    try:
        credential_path = Path(access_file or api_key_file).expanduser() if access_file or api_key_file else None
        if access_file:
            if (sandbox_mode or os.environ.get("INDIECODE_SERVER_SANDBOX", "docker")).strip() == "process":
                raise ValueError("scoped server keys require Docker workers")
            principals = _access_principals(credential_path, workspace_root)
            audit_log = audit_log or str(Path(h.HARNESS_HOME) / "server-audit.jsonl")
        sandbox = load_sandbox(workspace_root, Path(h.HARNESS_HOME), credential_path, mode=sandbox_mode)
    except (SandboxError, OSError, ValueError) as error:
        raise SystemExit(f"ERROR: {error}") from None
    registry = RunRegistry(max_concurrent=_config_int("INDIECODE_MAX_CONCURRENT", 4, 1, 32), sandbox=sandbox)
    drain_timeout = _config_int("INDIECODE_SERVER_DRAIN_TIMEOUT", 15, 0, 600)
    callback_hosts = {host.strip().lower() for host in
                      os.environ.get("INDIECODE_SERVER_CALLBACK_HOSTS", "").split(",") if host.strip()}
    if not h.PROVIDERS:
        h.load_providers()

    try:
        if audit_log:
            path = Path(audit_log).expanduser()
            if path.resolve().is_relative_to(workspace_root):
                raise ValueError("server audit log must be outside the workspace")
            audit = AccessAudit(path)
        server = _HTTPServer(host, port, keys, workspace_root, registry, callback_hosts,
                             principals=principals, audit=audit)
    except (SandboxError, OSError, ValueError) as error:
        if audit is not None:
            audit.close()
        raise SystemExit(f"ERROR: {error}") from None
    if not (keys or principals) and not ipaddress.ip_address(server.server_address[0]).is_loopback:
        server.server_close()
        raise SystemExit("ERROR: the bound address requires API authentication")
    actual_port = server.server_address[1]
    addr = f"[{host}]" if ":" in host else host
    print(f"indiecode server v{h.__version__} listening on http://{addr}:{actual_port}", flush=True)
    print(f"  workspace: {workspace_root}", flush=True)
    print(f"  workers: {'docker' if sandbox else 'process'}", flush=True)
    print("  auth: Bearer token required" if keys or principals else "  auth: disabled (local only)", flush=True)

    shutdown_started = threading.Event()

    def _drain_and_stop():
        try:
            registry.drain(drain_timeout)
        finally:
            server.shutdown()

    def _shutdown(sig, frame):
        if not shutdown_started.is_set():
            shutdown_started.set()
            print("\n[shutting down...]", flush=True)
            threading.Thread(target=_drain_and_stop, daemon=True).start()

    previous_handlers = {}
    if threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[signum] = signal.signal(signum, _shutdown)

    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        if not shutdown_started.is_set():
            registry.drain(0)
        server.server_close()
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)


def cli_main(argv=None):
    parser = argparse.ArgumentParser(description="indiecode server")
    parser.add_argument("--host", default="127.0.0.1", help="bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="bind port (default: 8080)")
    parser.add_argument("--api-key-file", help="file containing API keys (one per line)")
    parser.add_argument("--access-file", help="JSON access policy for Docker worker keys")
    parser.add_argument("--audit-log", help="private JSON Lines access log outside the workspace")
    parser.add_argument("--sandbox", choices=("docker", "process"),
                        help="worker isolation policy (host default: docker)")
    parser.add_argument("--no-extensions", action="store_true",
                        help="skip plugins, MCP and shell hooks in workers")
    parser.add_argument("--no-checkpoint", action="store_true",
                        help="disable per-turn git checkpoints in workers")
    args = parser.parse_args(argv)
    if args.no_extensions:
        h.STATE.NO_EXTENSIONS = True
    if args.no_checkpoint:
        h.STATE.CHECKPOINTS_ENABLED = False
    serve(args.host, args.port, args.api_key_file, sandbox_mode=args.sandbox,
          access_file=args.access_file, audit_log=args.audit_log)


if __name__ == "__main__":
    cli_main()
