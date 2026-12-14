"""One long-lived, single-turn-at-a-time JSONL connection over stdio."""
import json
import queue
import select
import sys
import threading

from . import core, sessions
from .state import STATE, _redact

MAX_LINE = 1024 * 1024


def _stdout_closed() -> bool:
    """Return True when stdout is a broken pipe/socket whose reader disconnected."""
    if not hasattr(select, "poll"):
        return False
    try:
        fd = sys.stdout.fileno()
    except (AttributeError, OSError, ValueError):
        return False
    try:
        poller = select.poll()
        poller.register(fd, 0)
        events = poller.poll(0)
        return bool(events and (events[0][1] & (select.POLLERR | select.POLLHUP | select.POLLNVAL)))
    except (OSError, ValueError):
        return False


class Connection:
    def __init__(self, session):
        self.session = session
        self.lock = threading.RLock()
        self.active = None
        self.thread = None
        self.abort = threading.Event()
        self.steering = queue.Queue(maxsize=16)

    def send(self, request_id, **fields):
        with self.lock:
            try:
                print(json.dumps({"id": request_id, **fields}), flush=True)
            except (BrokenPipeError, OSError):
                self.abort.set()

    def event(self, payload):
        with self.lock:
            self.send(self.active, type="event", event=payload)

    def turn(self, request_id, prompt):
        try:
            if self.abort.is_set():
                terminal = dict(type="aborted")
            else:
                # Transport input is literal, including @file and slash commands.
                user = {"role": "user", "content": prompt}
                self.session.messages.append(user)
                self.session.append({"type": "message", "message": user})
                result = core.run_turn(self.session.messages, self.session,
                                       steering_q=self.steering, abort_evt=self.abort)
                if self.session.blocked:
                    terminal = dict(type="error", reason="blocked", error=_redact(result))
                else:
                    terminal = dict(type="done", result=_redact(result))
        except KeyboardInterrupt:
            terminal = dict(type="aborted")
        except Exception as exc:
            reason = "failed"
            if isinstance(exc, core.RoundLimitError):
                reason = "max_rounds"
            elif isinstance(exc, core.operations.VerificationError):
                reason = "verification_failed"
            elif isinstance(exc, core.workflows.BudgetError):
                reason = "budget"
            elif isinstance(exc, PermissionError):
                reason = "denied"
            terminal = dict(type="error", reason=reason, error=_redact(exc))
        with self.lock:
            if self.abort.is_set():
                terminal = dict(type="aborted")
            self.active = None
            self.send(request_id, **terminal)

    def dispatch(self, obj):
        request_id = obj.get("id") if isinstance(obj, dict) else None
        if not (type(request_id) is int or isinstance(request_id, str) and 0 < len(request_id) <= 128):
            self.send(None, type="error", reason="invalid_request", error="expected a string or integer id")
            return
        method = obj.get("method")
        with self.lock:
            def reject(reason, detail):
                self.send(request_id, type="error", reason=reason, error=detail)
            if request_id == self.active:
                self.send(None, type="error", reason="duplicate_id", error="id belongs to the active prompt")
                return
            if method in ("prompt", "steer"):
                text = obj.get("text")
                if not isinstance(text, str) or not text.strip():
                    return reject("invalid_request", "expected non-empty text")
            if method == "prompt":
                if self.active is not None:
                    return reject("busy", "one prompt at a time")
                self.active = request_id
                self.abort = threading.Event()
                self.steering = queue.Queue(maxsize=16)
                thread = threading.Thread(target=self.turn, args=(request_id, text))
                try:
                    thread.start()
                except Exception:
                    self.active = None
                    raise
                self.thread = thread
                self.send(request_id, type="started")
            elif method in ("steer", "abort"):
                if self.active is None:
                    return reject("idle", "no active prompt")
                if obj.get("target") != self.active or type(obj.get("target")) is not type(self.active):
                    return reject("invalid_target", "target must identify the active prompt")
                if method == "steer":
                    try:
                        self.steering.put_nowait(text)
                    except queue.Full:
                        return reject("busy", "steering queue full")
                else:
                    self.abort.set()
                self.send(request_id, type="ack", target=self.active)
            elif method == "status":
                self.send(request_id, type="status", active=self.active,
                          session_id=sessions._session_stem(self.session))
            elif method == "close":
                if self.active is not None:
                    return reject("busy", "finish or abort the current prompt first")
                self.send(request_id, type="closed")
                return True
            else:
                reject("invalid_request", "unknown method")

    def serve(self, stream):
        self.send(None, type="ready", protocol=1, session_id=sessions._session_stem(self.session))
        closed_cleanly = False
        while line := stream.readline(MAX_LINE + 1):
            if len(line) > MAX_LINE:
                while line and not line.endswith(b"\n"):
                    line = stream.readline(MAX_LINE + 1)
                self.send(None, type="error", reason="too_large", error="line exceeds 1 MiB")
                continue
            try:
                obj = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError):
                self.send(None, type="error", reason="invalid_json", error="expected a UTF-8 JSON object")
                continue
            if self.dispatch(obj):
                closed_cleanly = True
                break
        if self.thread:
            while self.thread.is_alive():
                if not closed_cleanly and _stdout_closed():
                    self.abort.set()
                self.thread.join(timeout=0.05)


def serve_stdio(session):
    conn = Connection(session)
    previous_json_mode = STATE.JSON_MODE
    STATE.JSON_MODE = True
    STATE.RPC_SINK = conn.event
    try:
        conn.serve(sys.stdin.buffer)
    finally:
        conn.abort.set()
        if conn.thread:
            conn.thread.join()
        STATE.RPC_SINK = None
        STATE.JSON_MODE = previous_json_mode
        session.close()
