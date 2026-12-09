"""Provider registry, model discovery, usage, HTTP transport, and SSE chat."""
import http.client
import io
import json
import os
import queue
import random
import re
import shlex
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from .state import BUILTIN_PROVIDERS, STATE, _emit, _env, _log, _redact, dim
from .tools.common import write_private_json

MODELS_TTL = 300  # seconds a fetched /models list stays cached

RETRYABLE_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
RETRYABLE_ERROR_TYPES = frozenset({
    "rate_limit_error", "overloaded_error", "server_error",
    "service_unavailable", "timeout_error", "api_connection_error",
})
NON_RETRYABLE_ERROR_TYPES = frozenset({
    "invalid_request_error", "authentication_error", "permission_error",
    "not_found_error", "insufficient_quota", "billing_error",
    "invalid_api_key", "model_not_found",
})


class _DetailedHTTPError(urllib.error.HTTPError):
    """HTTPError subclass that includes parsed JSON provider error details in str(err)
    while keeping .code, .headers, and .read() 100% compatible with urllib.error.HTTPError."""

    def __init__(self, url: str, code: int, msg: str, hdrs, body: bytes):
        self._raw_body = body if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8", "replace")
        self.detail = _extract_json_error_message(self._raw_body)
        super().__init__(url, code, msg, hdrs, io.BytesIO(self._raw_body))

    def __str__(self):
        base = f"HTTP Error {self.code}: {self.reason}"
        if self.detail and self.detail not in base:
            return f"{base} — {self.detail}"
        return base


def _extract_json_error_message(body: bytes | str) -> str:
    """Best-effort extraction of `{message}` or `{error: {message}}` from an error body."""
    if not body:
        return ""
    text = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body)
    text = text.strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text[:300]
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"].strip():
            return err["message"].strip()[:500]
        if isinstance(err, str) and err.strip():
            return err.strip()[:500]
        if isinstance(parsed.get("message"), str) and parsed["message"].strip():
            return parsed["message"].strip()[:500]
        if isinstance(parsed.get("detail"), str) and parsed["detail"].strip():
            return parsed["detail"].strip()[:500]
    return text[:300]


def http_error_detail(err: Exception) -> str:
    """Return provider error detail text for an exception without destroying HTTPError.read()."""
    if isinstance(err, _DetailedHTTPError):
        return err.detail or str(err)
    if isinstance(err, urllib.error.HTTPError):
        cached = getattr(err, "_indiecode_detail", None)
        if cached is not None:
            return cached
        detail = ""
        try:
            raw = err.read()
            if isinstance(raw, (bytes, bytearray)) and raw:
                detail = _extract_json_error_message(raw)
                # Preserve body for downstream callers that call err.read()
                err.fp = io.BytesIO(raw)
        except Exception:
            pass
        try:
            err._indiecode_detail = detail
        except Exception:
            pass
        return f"{err} — {detail}" if detail else str(err)
    return str(err)


CONTEXT_OVERFLOW_PATTERNS = re.compile(
    r"context.{0,20}(?:length|window)|maximum.{0,20}tokens|prompt is too long|"
    r"input length exceeds|too many tokens|exceeds.{0,20}context",
    re.IGNORECASE,
)


def is_context_overflow_error(err: Exception) -> bool:
    """True when an API error indicates the prompt exceeded the model's context window."""
    if isinstance(err, urllib.error.HTTPError) and err.code not in (400, 413, 422):
        return False
    return bool(CONTEXT_OVERFLOW_PATTERNS.search(http_error_detail(err)))


def _is_reasoning_effort_rejection(err: Exception) -> bool:
    """True when an endpoint rejected `reasoning_effort` with a 4xx/validation error."""
    if isinstance(err, urllib.error.HTTPError) and err.code not in (400, 422):
        return False
    text = http_error_detail(err)
    return bool(
        re.search(r"reasoning[_ ]effort", text, re.IGNORECASE)
        and re.search(r"400|422|unsupported|unknown|invalid|unexpected|not supported|unrecognized", text, re.IGNORECASE)
    )


class ProviderError(RuntimeError):
    """Structured API/stream error preserving HTTP status and provider error type/code."""

    def __init__(self, message: str, *, status_code: int | None = None,
                 error_type: str | None = None, error_code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.error_type = (error_type or "").lower() or None
        self.error_code = (str(error_code).lower() if error_code is not None else None)

    @classmethod
    def from_payload(cls, err, prefix: str = "API error: ") -> "ProviderError":
        msg = _stream_error_message(err)
        status_code = None
        error_type = None
        error_code = None
        if isinstance(err, dict):
            error_type = err.get("type")
            error_code = err.get("code")
            raw_status = err.get("status") or err.get("status_code") or err.get("code")
            if isinstance(raw_status, int) and 100 <= raw_status <= 599:
                status_code = raw_status
            elif isinstance(raw_status, str) and raw_status.isdigit():
                val = int(raw_status)
                if 100 <= val <= 599:
                    status_code = val
        return cls(prefix + msg, status_code=status_code,
                   error_type=error_type, error_code=error_code)


def load_providers(strict: bool = False):
    user = {}
    f = STATE.HARNESS_HOME / "providers.json"
    if f.is_file():
        try:
            data = json.loads(f.read_text())
            raw = data.get("providers", data) if isinstance(data, dict) else {}
            for name, cfg in raw.items():
                if isinstance(cfg, dict) and cfg.get("base_url"):
                    user[str(name)] = cfg
        except (json.JSONDecodeError, OSError) as e:
            _log(f"[providers.json failed: {e}]")
            if strict:
                raise
    merged = {k: dict(v) for k, v in BUILTIN_PROVIDERS.items()}
    merged.update({k: dict(v) for k, v in user.items()})
    merged.setdefault("env", {"base_url": STATE.BASE_URL, "api_key": STATE.API_KEY,
                              "model": STATE.MODEL})
    wanted = (STATE.PROVIDER_OVERRIDE or _env("INDIECODE_PROVIDER", "HARNESS_PROVIDER", "")
              or next((n for n, c in merged.items() if c.get("default")), "env"))
    if wanted not in merged:
        if wanted != "env":
            _log(f"[unknown provider '{wanted}' — falling back to 'env']")
        wanted = "env"
    STATE.PROVIDERS.clear()
    STATE.PROVIDERS.update(merged)
    STATE.USER_PROVIDERS.clear()
    STATE.USER_PROVIDERS.update(user)
    STATE._KEY_CMD_CACHE.clear()
    set_active_provider(wanted)


def _default_provider() -> str:
    for name, cfg in STATE.PROVIDERS.items():
        if cfg.get("default"):
            return name
    return "env"


def set_active_provider(name: str):
    if name not in STATE.PROVIDERS:
        raise ValueError(f"unknown provider '@{name}' (see /providers)")
    STATE.ACTIVE_PROVIDER = name


def save_providers():
    """Persist only user entries; builtins ship with the harness."""
    write_private_json(STATE.HARNESS_HOME / "providers.json", {"providers": STATE.USER_PROVIDERS})


def _resolve_api_key_command(name: str, cmd) -> str:
    """Execute a configured `api_key_command` (list or argv string, shell=False)
    and cache the trimmed stdout key per provider for this process."""
    if name in STATE._KEY_CMD_CACHE:
        return STATE._KEY_CMD_CACHE[name]
    if isinstance(cmd, (list, tuple)):
        argv = [str(c) for c in cmd if str(c)]
    elif isinstance(cmd, str):
        argv = shlex.split(cmd)
    else:
        raise ValueError(f"provider '{name}' api_key_command must be a string or list")
    if not argv:
        raise ValueError(f"provider '{name}' api_key_command is empty")
    try:
        res = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"api_key_command failed for provider '{name}': {e}") from e
    key = res.stdout.strip()
    if key:
        STATE._KEY_CMD_CACHE[name] = key
    return key


def provider_endpoint(name: str) -> tuple:
    """(base_url, api_key) for a provider.
    Precedence: api_key_env (if non-empty) > api_key_command > literal api_key."""
    cfg = STATE.PROVIDERS.get(name)
    if cfg is None:
        raise ValueError(f"unknown provider '{name}' (see /providers)")
    key = ""
    if cfg.get("api_key_env"):
        key = os.environ.get(cfg["api_key_env"], "")
    if not key and cfg.get("api_key_command"):
        key = _resolve_api_key_command(name, cfg["api_key_command"])
    if not key:
        key = cfg.get("api_key") or ""
    return cfg["base_url"], key


def resolve_model_ref(ref: str | None, _depth: int = 0) -> tuple:
    """Resolve a model reference to (base_url, api_key, bare_model_id).
    '@prov:id' -> that provider; '@prov' -> its default model; bare/None ->
    the active provider and its configured (or global) default model."""
    if not STATE.PROVIDERS:
        load_providers()
    if ref and ref.startswith("@"):
        name, _, model_id = ref[1:].partition(":")
        if name not in STATE.PROVIDERS:
            raise ValueError(f"unknown provider '@{name}' (see /providers)")
        base_url, key = provider_endpoint(name)
        if not model_id:
            model_id = STATE.PROVIDERS[name].get("model") or STATE.MODEL
        if isinstance(model_id, str) and model_id.startswith("@"):
            if _depth >= 2:
                raise ValueError(f"circular model reference '{model_id}'")
            return resolve_model_ref(model_id, _depth + 1)
        return base_url, key, model_id
    base_url, key = provider_endpoint(STATE.ACTIVE_PROVIDER)
    model_id = (ref or STATE.PROVIDERS[STATE.ACTIVE_PROVIDER].get("model") or STATE.MODEL)
    if isinstance(model_id, str) and model_id.startswith("@"):
        if _depth >= 2:
            raise ValueError(f"circular model reference '{model_id}'")
        return resolve_model_ref(model_id, _depth + 1)
    if not model_id:
        raise ValueError("no model selected; use /models @provider:MODEL")
    return base_url, key, model_id


@dataclass
class UsageStats:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    requests: int = 0
    cost_usd: float = 0.0
    cost_known: bool = False
    lock: object = field(default_factory=threading.Lock, repr=False, compare=False)

    def add(self, usage: dict, model_id: str):
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or prompt + completion)
        price = _model_price(model_id)
        with self.lock:
            self.prompt_tokens += prompt
            self.completion_tokens += completion
            self.total_tokens += total
            self.requests += 1
            if price is not None:
                self.cost_usd += prompt / 1e6 * price[0] + completion / 1e6 * price[1]
                self.cost_known = True

    def snapshot(self):
        with self.lock:
            return {"prompt_tokens": self.prompt_tokens,
                    "completion_tokens": self.completion_tokens,
                    "total_tokens": self.total_tokens, "requests": self.requests,
                    "cost_usd": round(self.cost_usd, 6) if self.cost_known else None}


STATE.GLOBAL_USAGE = UsageStats()


def load_prices(strict: bool = False):
    f = STATE.HARNESS_HOME / "pricing.json"
    if not f.is_file():
        return
    try:
        data = json.loads(f.read_text())
        for model, prices in data.items():
            if isinstance(prices, dict):
                prices = (prices.get("input"), prices.get("output"))
            if isinstance(prices, (list, tuple)) and len(prices) == 2:
                STATE.MODEL_PRICES_PER_M[model] = (float(prices[0]), float(prices[1]))
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as e:
        _log(f"[pricing.json failed: {e}]")
        if strict:
            raise


def _model_price(model_id: str):
    matches = [(name, price) for name, price in STATE.MODEL_PRICES_PER_M.items()
               if model_id == name or model_id.startswith(name + "-")]
    return max(matches, key=lambda item: len(item[0]))[1] if matches else None


def _messages_raw_chars(messages: list) -> int:
    """Character count of text/tool payloads in `messages`, excluding base64 images."""
    total = 0
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            text_parts = [p.get("text", "") for p in content
                          if isinstance(p, dict) and p.get("type") == "text"]
            norm = {**m, "content": "\n".join(text_parts)}
            total += len(json.dumps(norm, ensure_ascii=False))
        else:
            total += len(json.dumps(m, ensure_ascii=False))
    return total


def _record_usage(runtime, usage, prompt_chars: int = 0):
    if not isinstance(usage, dict) or not usage:
        return
    runtime.usage.add(usage, runtime.model_id)
    STATE.GLOBAL_USAGE.add(usage, runtime.model_id)
    if prompt_chars > 0 and usage.get("prompt_tokens"):
        STATE.record_token_calibration(prompt_chars, int(usage["prompt_tokens"]))
    if runtime.session is not None:
        runtime.session.append({"type": "usage", "usage": usage,
                                "totals": runtime.usage.snapshot()})
    snapshot = STATE.GLOBAL_USAGE.snapshot()
    _emit({"type": "usage", **snapshot})
    if STATE.TUI is not None:
        STATE.TUI.event_queue.put(("usage", snapshot))


@dataclass(frozen=True)
class RuntimeState:
    """Immutable per-run routing/cancellation snapshot."""
    base_url: str
    api_key: str
    model_id: str
    abort_evt: object = None
    usage: UsageStats = field(default_factory=UsageStats, compare=False)
    session: object = field(default=None, compare=False)
    local_state: dict = field(default_factory=dict, compare=False)
    request_timeout: float = 600
    model_capabilities: dict = field(default_factory=dict, compare=False)
    reasoning_effort: str = ""
    session_trust: bool = False

    @classmethod
    def from_ref(cls, ref=None, abort_evt=None, session=None):
        base_url, key, model_id = resolve_model_ref(ref)
        usage = session.usage if session is not None and hasattr(session, "usage") else UsageStats()
        provider = ref[1:].partition(":")[0] if isinstance(ref, str) and ref.startswith("@") else STATE.ACTIVE_PROVIDER
        cfg = STATE.PROVIDERS.get(provider, {})
        effort = STATE.REASONING_EFFORT or str(cfg.get("reasoning_effort") or "")
        trusted = bool(STATE.SESSION_TRUST or getattr(session, "trusted", False))
        return cls(base_url, key, model_id, abort_evt, usage, session, {},
                   float(cfg.get("timeout", 600)), dict(cfg.get("capabilities", {})),
                   effort, trusted)


def _get_models(base_url: str, api_key: str, timeout: float = 10) -> list:
    """GET {base_url}/models -> [(id, context_tokens_or_None)]."""
    req = urllib.request.Request(
        base_url.rstrip("/") + "/models",
        headers={"Authorization": f"Bearer {api_key}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
    out = []
    for m in data.get("data", []):
        ctx = m.get("max_model_len") or m.get("context_length")
        try:
            ctx = int(ctx) if ctx else None
        except (TypeError, ValueError):
            ctx = None
        out.append((m.get("id", "?"), ctx))
    return out


def fetch_models_detail(name: str, force: bool = False) -> tuple:
    """Return (models, error). Stale cache remains usable on fetch failure."""
    now = time.monotonic()
    hit = STATE._MODELS_CACHE.get(name)
    if hit and not force and now - hit[0] < MODELS_TTL:
        return hit[1], ""
    try:
        cfg = STATE.PROVIDERS.get(name, {})
        args = (*provider_endpoint(name),)
        if cfg.get("timeout"):
            models = _get_models(*args, timeout=cfg["timeout"])
        else:
            models = _get_models(*args)
        STATE._MODELS_CACHE[name] = (now, models)
        return models, ""
    except Exception as e:
        return (hit[1] if hit else []), _redact(str(e))


def fetch_models(name: str, force: bool = False) -> list:
    models, error = fetch_models_detail(name, force)
    if error:
        _log(f"[fetch models failed for '{name}': {error}]")
    return models


def _provider_usable(name: str) -> bool:
    cfg = STATE.PROVIDERS.get(name, {})
    return bool(name == "env" or name in STATE.USER_PROVIDERS
                or (cfg.get("api_key") and name not in BUILTIN_PROVIDERS)
                or cfg.get("api_key_command")
                or os.environ.get(cfg.get("api_key_env", "")))


def fetch_all_models(force: bool = False) -> dict:
    """Fetch all usable providers concurrently; one failure cannot hide others."""
    names = [n for n in STATE.PROVIDERS if _provider_usable(n)]
    out = {}
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(names)))) as ex:
        futures = {n: ex.submit(fetch_models_detail, n, force) for n in names}
        for name, future in futures.items():
            models, error = future.result()
            out[name] = {"models": models, "error": error}
    return out


_HTTP_POOL: dict = {}  # (scheme, host, port) -> [HTTPConnection, ...]
_HTTP_POOL_LOCK = threading.Lock()
_HTTP_POOL_MAX_PER_KEY = 4


class _KeepAliveResponse:
    """Wraps an http.client.HTTPResponse and returns clean keep-alive sockets
    to `_HTTP_POOL` on normal completion, or closes the socket on abort/error."""
    def __init__(self, pool_key, conn, resp):
        self._key = pool_key
        self._conn = conn
        self._resp = resp
        self._released = False
        self._aborted = False
        self.status = resp.status
        self.headers = resp.headers

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self._aborted = True
        self._release()

    def read(self, amt=None):
        return self._resp.read() if amt is None else self._resp.read(amt)

    def readline(self):
        return self._resp.readline()

    def __iter__(self):
        while True:
            ln = self._resp.readline()
            if not ln:
                break
            yield ln

    def close(self):
        self._aborted = True
        try:
            self._resp.close()
        except Exception:
            pass
        try:
            self._conn.close()
        except Exception:
            pass

    def _release(self):
        if self._released:
            return
        self._released = True
        if self._aborted or getattr(self._resp, "will_close", True):
            self.close()
            return
        try:
            if not self._resp.isclosed():
                if self._conn.sock is not None:
                    self._conn.sock.settimeout(0.05)
                self._resp.read()
            if self._resp.isclosed() and self._conn.sock is not None:
                with _HTTP_POOL_LOCK:
                    bucket = _HTTP_POOL.setdefault(self._key, [])
                    if len(bucket) < _HTTP_POOL_MAX_PER_KEY:
                        bucket.append(self._conn)
                        return
        except Exception:
            pass
        try:
            self._conn.close()
        except Exception:
            pass


def _checkout_http_conn(scheme: str, host: str, port: int, timeout: float):
    key = (scheme, host, port)
    with _HTTP_POOL_LOCK:
        bucket = _HTTP_POOL.get(key)
        conn = bucket.pop() if bucket else None
    if conn is not None:
        conn.timeout = timeout
        if conn.sock is not None:
            try:
                conn.sock.settimeout(timeout)
                return key, conn, True
            except OSError:
                try:
                    conn.close()
                except Exception:
                    pass
    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    return key, cls(host, port, timeout=timeout), False


def _post(payload: dict, base_url: str | None = None, api_key: str | None = None,
          timeout: float = 600):
    if base_url is None:
        base_url, api_key = provider_endpoint(STATE.ACTIVE_PROVIDER)
    url = base_url.rstrip("/") + "/chat/completions"
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or os.environ.get("https_proxy") or os.environ.get("http_proxy")):
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"})
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            err_body = e.read() if e.fp is not None else b""
            raise _DetailedHTTPError(url, e.code, e.reason, e.headers, err_body) from None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    body = json.dumps(payload).encode()
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "Connection": "keep-alive",
        "Content-Length": str(len(body)),
    }
    for try_idx in range(2):
        key, conn, reused = _checkout_http_conn(parsed.scheme, parsed.hostname, port, timeout)
        try:
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            if resp.status >= 400:
                err_body = resp.read()
                ka = _KeepAliveResponse(key, conn, resp)
                ka._release()
                raise _DetailedHTTPError(url, resp.status, resp.reason, resp.headers, err_body)
            return _KeepAliveResponse(key, conn, resp)
        except urllib.error.HTTPError:
            raise
        except (http.client.HTTPException, ConnectionError, BrokenPipeError, OSError):
            try:
                conn.close()
            except Exception:
                pass
            if reused and try_idx == 0:
                continue
            raise


def _post_cancellable(payload, base_url, api_key, abort_evt, timeout=600):
    """Run _post in a helper thread when cancellation is requested so DNS/connect can abort."""
    if abort_evt is None:
        return (_post(payload, base_url, api_key) if timeout == 600 else
                _post(payload, base_url, api_key, timeout))
    result = queue.Queue(maxsize=1)

    def open_request():
        try:
            resp = (_post(payload, base_url, api_key) if timeout == 600 else
                    _post(payload, base_url, api_key, timeout))
            if abort_evt.is_set():
                resp.close()
                return
            result.put((True, resp))
        except BaseException as e:
            result.put((False, e))

    threading.Thread(target=open_request, daemon=True).start()
    while True:
        if abort_evt.is_set():
            raise KeyboardInterrupt
        try:
            ok, value = result.get(timeout=0.1)
            if ok:
                return value
            raise value
        except queue.Empty:
            pass


def detect_context_tokens(model_ref: str | None = None) -> int | None:
    """Query a provider for a model's context window and warm _MODELS_CACHE."""
    try:
        base_url, key, model_id = resolve_model_ref(model_ref)
        prov = (model_ref[1:].partition(":")[0]
                if isinstance(model_ref, str) and model_ref.startswith("@")
                else STATE.ACTIVE_PROVIDER)
        models = _get_models(base_url, key)
        if prov in STATE.PROVIDERS and models:
            STATE._MODELS_CACHE[prov] = (time.monotonic(), models)
        for mid, ctx in models:
            if mid == model_id and ctx:
                return ctx
    except Exception:
        return None
    return None


# Fallback patterns used ONLY when an error lacks a structured HTTP status/type.
RETRYABLE_PATTERNS = re.compile(
    r"overloaded|server_busy|high demand|at capacity|rate.?limit|too many requests|"
    r"admission ceiling|temporarily|timed? ?out|timeout|connection|"
    r"\b(429|500|502|503|504)\b|internal server error|bad gateway|service unavailable",
    re.IGNORECASE)
NON_RETRYABLE_PATTERNS = re.compile(
    r"insufficient_quota|quota exceeded|out of budget|billing|usage limit|"
    r"unauthorized|invalid api key|forbidden|model not found|"
    r"\b(400|401|403|404|422)\b|invalid request|bad request",
    re.IGNORECASE)


def _retry_after_seconds(err: Exception) -> float | None:
    """Extract numeric Retry-After delay (in seconds, capped to 60s) if present."""
    headers = getattr(err, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("Retry-After")
    except Exception:
        return None
    if raw is None:
        return None
    try:
        val = float(str(raw).strip())
        if val >= 0:
            return min(val, 60.0)
    except ValueError:
        pass
    return None


def _is_retryable(err: Exception) -> bool:
    """Structured retry classification:
    1. HTTP status code on urllib.error.HTTPError (before URLError subclass check!)
    2. Structured ProviderError status_code / error_type / error_code
    3. Transport-level socket/connection errors
    4. Regex fallback for unstructured RuntimeError messages."""
    if isinstance(err, urllib.error.HTTPError):
        code = int(getattr(err, "code", 0) or 0)
        if code in RETRYABLE_HTTP_CODES or 500 <= code <= 599:
            return True
        if 400 <= code < 500:
            return False
    if isinstance(err, ProviderError):
        if err.status_code is not None:
            if err.status_code in RETRYABLE_HTTP_CODES or 500 <= err.status_code <= 599:
                return True
            if 400 <= err.status_code < 500:
                return False
        if err.error_type in NON_RETRYABLE_ERROR_TYPES or err.error_code in NON_RETRYABLE_ERROR_TYPES:
            return False
        if err.error_type in RETRYABLE_ERROR_TYPES or err.error_code in RETRYABLE_ERROR_TYPES:
            return True
    # Connection-level errors (HTTPError was already handled above).
    if isinstance(err, (urllib.error.URLError, TimeoutError, ConnectionError, OSError)):
        return True
    msg = str(err)
    has_retryable = bool(RETRYABLE_PATTERNS.search(msg))
    has_non_retryable = bool(NON_RETRYABLE_PATTERNS.search(msg))
    if has_non_retryable and not has_retryable:
        return False
    if has_retryable:
        # Explicit permanent billing/auth errors win even if message mentions "temporarily"
        if re.search(r"insufficient_quota|quota exceeded|invalid api key|unauthorized|\b401\b|\b403\b",
                     msg, re.IGNORECASE):
            return False
        return True
    return False


def chat(messages: list, tools: list | None = None, retries: int = 3,
         stream: bool = True, model: str | None = None, abort_evt=None,
         runtime: RuntimeState | None = None):
    if runtime is None:
        runtime = RuntimeState.from_ref(model, abort_evt)
    base_url, api_key, model_id = runtime.base_url, runtime.api_key, runtime.model_id
    caps = runtime.model_capabilities
    if caps.get("stream") is False:
        stream = False
    if any(isinstance(m.get("content"), list) and any(
            isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
           for m in messages) and caps.get("vision") is False:
        raise ValueError(f"model '{model_id}' does not support image input")
    payload = {"model": model_id, "messages": messages, "stream": stream}
    if runtime.reasoning_effort and caps.get("reasoning") is not False:
        payload["reasoning_effort"] = runtime.reasoning_effort
    if stream and caps.get("usage") is not False:
        payload["stream_options"] = {"include_usage": True}
    if tools and caps.get("tools") is not False:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    prompt_chars = _messages_raw_chars(messages)
    attempt = 0
    usage_fallback_done = False
    effort_fallback_done = False
    while attempt < max(1, retries):
        try:
            if stream:
                return _stream_chat(payload, base_url, api_key, abort_evt=abort_evt,
                                    runtime=runtime, prompt_chars=prompt_chars)
            with _post_cancellable(payload, base_url, api_key, abort_evt, runtime.request_timeout) as resp:
                stop = threading.Event()
                watcher = None
                if abort_evt is not None:
                    watcher = threading.Thread(target=_abort_watcher,
                                               args=(resp, abort_evt, stop), daemon=True)
                    watcher.start()
                try:
                    d = json.loads(resp.read())
                except (OSError, ValueError, AttributeError) as e:
                    if abort_evt is not None and abort_evt.is_set():
                        raise KeyboardInterrupt from e
                    raise
                finally:
                    stop.set()
                if abort_evt is not None and abort_evt.is_set():
                    raise KeyboardInterrupt
            if d.get("error"):
                raise ProviderError.from_payload(d["error"], prefix="API error: ")
            _record_usage(runtime, d.get("usage"), prompt_chars=prompt_chars)
            choices = d.get("choices") or []
            if not choices:
                raise RuntimeError(f"API returned no choices: {str(d)[:200]}")
            msg = choices[0].get("message") or {}
            return (msg.get("content") or "", msg.get("tool_calls") or None,
                    msg.get("reasoning_content") or "")
        except Exception as e:
            err_text = http_error_detail(e)
            if (not usage_fallback_done and stream and "stream_options" in payload
                    and re.search(r"stream_options|include_usage", err_text, re.I)
                    and re.search(r"400|422|unsupported|unknown|invalid|unrecognized", err_text, re.I)):
                usage_fallback_done = True
                payload.pop("stream_options", None)
                _log("[provider rejected usage streaming; retrying without stream_options]")
                continue
            if (not effort_fallback_done and "reasoning_effort" in payload
                    and _is_reasoning_effort_rejection(e)):
                effort_fallback_done = True
                payload.pop("reasoning_effort", None)
                _log("[provider rejected reasoning_effort; retrying without it]")
                continue
            if attempt >= retries - 1 or not _is_retryable(e):
                raise
            wait = (2 ** attempt) + random.uniform(0, 1)
            ra = _retry_after_seconds(e)
            if ra is not None:
                wait = max(wait, ra)
            _log(f"[retryable error: {e}; retry {attempt + 1}/{max(1, retries - 1)} in {wait:.1f}s]")
            attempt += 1
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                if abort_evt is not None and abort_evt.is_set():
                    raise KeyboardInterrupt
                time.sleep(min(0.1, deadline - time.monotonic()))


def _stream_error_message(err) -> str:
    if isinstance(err, dict):
        return str(err.get("message") or err)
    return str(err)


def _accumulate_chunk(chunk, content_parts, reasoning_parts, tool_calls, usage_sink=None):
    """Process one SSE chunk. Returns (content_delta, reasoning_delta)."""
    if chunk.get("error"):
        raise ProviderError.from_payload(chunk["error"], prefix="stream error from server: ")
    if usage_sink is not None and chunk.get("usage"):
        usage_sink.append(chunk["usage"])
    choices = chunk.get("choices") or [{}]
    delta = choices[0].get("delta") or {}
    content = delta.get("content")
    if content:
        content_parts.append(content)
    rc = delta.get("reasoning_content") or delta.get("reasoning")
    if rc:
        reasoning_parts.append(rc)
    for tc in delta.get("tool_calls") or []:
        idx = tc.get("index", 0)
        slot = tool_calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
        if tc.get("id"):
            slot["id"] = tc["id"]
        fn = tc.get("function") or {}
        if fn.get("name"):
            slot["name"] = fn["name"]
        if fn.get("arguments"):
            slot["arguments"] += fn["arguments"]
    return content, rc


def _read_stream_plain(resp, content_parts, reasoning_parts, tool_calls, tui=None,
                       abort_evt=None, usage_sink=None):
    wrote_reasoning = False
    for raw in resp:
        if abort_evt is not None and abort_evt.is_set():
            raise KeyboardInterrupt
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue
        content, rc = _accumulate_chunk(chunk, content_parts, reasoning_parts, tool_calls,
                                        usage_sink=usage_sink)
        if tui is not None:
            if content:
                tui.event_queue.put(("content", content))
            if rc:
                tui.event_queue.put(("reasoning", rc))
        else:
            if content and not STATE.JSON_MODE:
                if wrote_reasoning:
                    sys.stdout.write("\n")
                    wrote_reasoning = False
                sys.stdout.write(content)
                sys.stdout.flush()
            if rc and STATE.SHOW_REASONING and not STATE.JSON_MODE:
                sys.stdout.write(dim(rc))
                sys.stdout.flush()
                wrote_reasoning = True
    if tui is None and not STATE.JSON_MODE and (content_parts or wrote_reasoning):
        print()


def _abort_watcher(resp, abort_evt, stop_evt):
    while not stop_evt.wait(0.05):
        if abort_evt.is_set():
            try:
                resp.close()
            except Exception:
                pass
            return


def _read_stream_tui(resp, content_parts, reasoning_parts, tool_calls, tui, usage_sink=None):
    stop = threading.Event()
    watcher = threading.Thread(target=_abort_watcher,
                               args=(resp, tui.abort_event, stop), daemon=True)
    watcher.start()
    try:
        _read_stream_plain(resp, content_parts, reasoning_parts, tool_calls,
                           tui=tui, abort_evt=tui.abort_event, usage_sink=usage_sink)
    except (OSError, ValueError, AttributeError) as e:
        if tui.abort_event.is_set():
            raise KeyboardInterrupt from e
        raise
    finally:
        stop.set()
    if tui.abort_event.is_set():
        raise KeyboardInterrupt


def _stream_chat(payload: dict, base_url: str | None = None,
                 api_key: str | None = None, abort_evt=None, runtime=None,
                 prompt_chars: int = 0):
    if runtime is None:
        runtime = RuntimeState(base_url or "", api_key or "", payload.get("model", ""))
    base_url = runtime.base_url if base_url is None else base_url
    api_key = runtime.api_key if api_key is None else api_key
    content_parts, reasoning_parts = [], []
    tool_calls, usage_sink = {}, []
    tui = STATE.TUI
    if tui is not None and abort_evt is not None and abort_evt is not tui.abort_event:
        tui = None
    with _post_cancellable(payload, base_url, api_key, abort_evt, runtime.request_timeout) as resp:
        if tui is not None:
            _read_stream_tui(resp, content_parts, reasoning_parts, tool_calls, tui,
                             usage_sink=usage_sink)
        else:
            _read_stream_plain(resp, content_parts, reasoning_parts, tool_calls,
                               abort_evt=abort_evt, usage_sink=usage_sink)
    tcs = [
        {"id": v["id"] or f"call_{i}", "type": "function",
         "function": {"name": v["name"], "arguments": v["arguments"]}}
        for i, v in sorted(tool_calls.items())
    ]
    for usage in usage_sink:
        _record_usage(runtime, usage, prompt_chars=prompt_chars)
    if not content_parts and not tcs:
        raise RuntimeError("empty stream response (connection dropped or server error)")
    return "".join(content_parts), tcs or None, "".join(reasoning_parts)


__all__ = [
    n for n in globals()
    if not n.startswith("__") and n not in {
        "http", "io", "json", "os", "queue", "random", "re", "shlex", "socket",
        "ssl", "subprocess", "sys", "threading", "time", "urllib",
        "ThreadPoolExecutor", "dataclass", "field", "Path",
        "STATE", "_emit", "_env", "_log", "_redact", "dim", "write_private_json",
    }
]
