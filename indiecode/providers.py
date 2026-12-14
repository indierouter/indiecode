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
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from . import anthropic as _anthropic
from . import provider_relay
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
            raw = data.get("providers", data) if isinstance(data, dict) else None
            if not isinstance(raw, dict):
                raise ValueError("providers.json must contain a provider map")
            for name, cfg in raw.items():
                if isinstance(cfg, dict) and isinstance(cfg.get("base_url"), str) and cfg["base_url"].strip():
                    user[str(name)] = cfg
                elif strict:
                    raise ValueError(f"provider '{name}' needs a base_url")
        except (ValueError, OSError) as e:
            if strict:
                raise
            _log(f"[providers.json failed: {e}]")
    merged = {k: dict(v) for k, v in BUILTIN_PROVIDERS.items()}
    merged.update({k: dict(v) for k, v in user.items()})
    selected = STATE.ACTIVE_MODEL_OVERRIDE
    env_model = STATE.MODEL
    if selected and selected == STATE.MODEL:
        env_model = STATE.PROVIDERS.get("env", {}).get("model") or STATE.MODEL
        if env_model == selected and selected.startswith("@"):
            env_model = _env("INDIECODE_MODEL", "HARNESS_MODEL", "Qwen/Qwen4-35B-A3B")
    merged.setdefault("env", {"base_url": STATE.BASE_URL, "api_key": STATE.API_KEY,
                              "model": env_model})
    wanted = (STATE.PROVIDER_OVERRIDE or _env("INDIECODE_PROVIDER", "HARNESS_PROVIDER", "")
              or next((n for n, c in merged.items() if c.get("default")), "env"))
    if selected and selected == STATE.MODEL:
        if selected.startswith("@"):
            wanted = selected[1:].partition(":")[0]
        elif STATE.PROVIDERS and STATE.ACTIVE_PROVIDER in merged:
            wanted = STATE.ACTIVE_PROVIDER
    if wanted not in merged:
        if strict:
            raise ValueError(f"unknown provider '{wanted}'")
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


def select_model(ref: str, resolved_model_id: str | None = None):
    """Select a model for subsequent turns, including before provider loading."""
    if ref.startswith("@") and STATE.PROVIDERS:
        provider, _, model_id = ref[1:].partition(":")
        set_active_provider(provider)
        if not model_id and not STATE.PROVIDERS[provider].get("model") and resolved_model_id:
            ref = f"@{provider}:{resolved_model_id}"
    STATE.MODEL = STATE.ACTIVE_MODEL_OVERRIDE = ref


def _resolve_model_target(ref: str | None) -> tuple[str, str]:
    if not STATE.PROVIDERS:
        load_providers()
    if not ref and STATE.ACTIVE_MODEL_OVERRIDE == STATE.MODEL:
        ref = STATE.ACTIVE_MODEL_OVERRIDE
    provider = STATE.ACTIVE_PROVIDER
    visited = set()
    while True:
        model_id = ref
        if ref and ref.startswith("@"):
            provider, _, model_id = ref[1:].partition(":")
        if provider not in STATE.PROVIDERS:
            raise ValueError(f"unknown provider '@{provider}' (see /providers)")
        if not model_id:
            model_id = STATE.PROVIDERS[provider].get("model") or STATE.MODEL
            if model_id == ref == STATE.ACTIVE_MODEL_OVERRIDE:
                model_id = STATE.PROVIDERS.get("env", {}).get("model")
        if not model_id:
            raise ValueError("no model selected; use /models @provider:MODEL")
        if not model_id.startswith("@"):
            return provider, model_id
        if model_id in visited:
            raise ValueError(f"circular model reference '{model_id}'")
        visited.add(model_id)
        ref = model_id


def resolve_model_ref(ref: str | None) -> tuple:
    """Resolve a model reference to (base_url, api_key, bare_model_id)."""
    provider, model_id = _resolve_model_target(ref)
    base_url, key = provider_endpoint(provider)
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
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0

    def add(self, usage: dict, model_id: str):
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or prompt + completion)
        cache_write = int(usage.get("cache_creation_input_tokens") or 0)
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        price = _model_price(model_id)
        with self.lock:
            self.prompt_tokens += prompt
            self.completion_tokens += completion
            self.total_tokens += total
            self.requests += 1
            self.cache_creation_input_tokens += cache_write
            self.cache_read_input_tokens += cache_read
            if price is not None:
                input_price, output_price = price[:2]
                input_cost = max(0, prompt) * input_price
                if cache_write or cache_read:
                    rates = price[2:] or (input_price * 0.1, input_price * 1.25, input_price * 2)
                    long_writes = max(0, int((usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0))
                    uncached = max(0, prompt - cache_write - cache_read)
                    short_writes = max(0, cache_write - long_writes)
                    input_cost = (uncached * input_price
                                  + max(0, cache_read) * rates[0] + short_writes * rates[1]
                                  + long_writes * rates[2])
                self.cost_usd += (input_cost + max(0, completion) * output_price) / 1e6
                self.cost_known = True

    def snapshot(self):
        with self.lock:
            return {"prompt_tokens": self.prompt_tokens,
                    "completion_tokens": self.completion_tokens,
                    "total_tokens": self.total_tokens, "requests": self.requests,
                    "cache_creation_input_tokens": self.cache_creation_input_tokens,
                    "cache_read_input_tokens": self.cache_read_input_tokens,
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
                input_price, output_price = float(prices["input"]), float(prices["output"])
                STATE.MODEL_PRICES_PER_M[model] = (
                    input_price, output_price,
                    float(prices.get("cache_read", input_price * 0.1)),
                    float(prices.get("cache_write_5m", input_price * 1.25)),
                    float(prices.get("cache_write_1h", input_price * 2)),
                )
            elif isinstance(prices, (list, tuple)) and len(prices) == 2:
                STATE.MODEL_PRICES_PER_M[model] = (float(prices[0]), float(prices[1]))
    except (OSError, ValueError, TypeError, KeyError) as e:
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
    api: str = "openai"
    max_tokens: int = 4096
    prompt_caching: bool = False
    prompt_cache_ttl: str = "5m"

    @classmethod
    def from_ref(cls, ref=None, abort_evt=None, session=None):
        provider, model_id = _resolve_model_target(ref)
        base_url, key = provider_endpoint(provider)
        usage = session.usage if session is not None and hasattr(session, "usage") else UsageStats()
        cfg = STATE.PROVIDERS.get(provider, {})
        effort = STATE.REASONING_EFFORT or str(cfg.get("reasoning_effort") or "")
        trusted = bool(STATE.SESSION_TRUST or getattr(session, "trusted", False))
        api = _provider_api(cfg)
        if api == "anthropic":
            max_tokens = cfg.get("max_tokens", 4096)
            caching = cfg.get("prompt_caching", False)
            cache_ttl = cfg.get("prompt_cache_ttl", "5m")
            if type(max_tokens) is not int or max_tokens <= 0:
                raise ValueError("Anthropic max_tokens must be a positive integer")
            if not isinstance(caching, bool) or cache_ttl not in ("5m", "1h"):
                raise ValueError("Anthropic prompt_caching must be a boolean and prompt_cache_ttl must be '5m' or '1h'")
        else:
            max_tokens, caching, cache_ttl = 4096, False, "5m"
        return cls(base_url, key, model_id, abort_evt, usage, session,
                   request_timeout=float(cfg.get("timeout", 600)),
                   model_capabilities=model_capabilities(provider, model_id),
                   local_state={"provider": provider},
                   reasoning_effort=effort, session_trust=trusted, api=api,
                   max_tokens=max_tokens, prompt_caching=caching, prompt_cache_ttl=cache_ttl)


def _provider_api(cfg: dict) -> str:
    api = cfg.get("api", "openai")
    if api not in ("openai", "anthropic"):
        raise ValueError(f"unknown provider API {api!r}; use 'openai' or 'anthropic'")
    return api


def model_capabilities(provider, model):
    cfg = STATE.PROVIDERS.get(provider, {})
    found = getattr(STATE, "DISCOVERED_CAPS", {}).get((cfg.get("base_url"), model), {})
    return {**found, **dict(cfg.get("capabilities", {}))}


def _get_models(base_url: str, api_key: str, timeout: float = 10, *, api: str = "openai") -> list:
    """GET {base_url}/models -> [(id, context_tokens_or_None)]."""
    url = base_url.rstrip("/") + "/models"
    headers = _anthropic.headers(api_key) if api == "anthropic" else {"Authorization": f"Bearer {api_key}"}
    out = []
    cursor, seen = None, set()
    for _ in range(100):
        query = "?" + urllib.parse.urlencode({"after_id": cursor}) if cursor else ""
        if base_url == provider_relay.BASE_URL:
            conn = provider_relay.WorkerConnection(timeout)
            try:
                conn.request("GET", "/v1/models" + query)
                with conn.getresponse() as resp:
                    if resp.status != 200:
                        raise ValueError("provider model discovery failed")
                    data = json.loads(resp.read())
            finally:
                conn.close()
        else:
            req = urllib.request.Request(url + query, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read())
        for m in data.get("data", []):
            ctx = (m.get("max_input_tokens") if api == "anthropic" else
                   m.get("max_model_len") or m.get("context_length"))
            try:
                ctx = int(ctx) if ctx else None
            except (TypeError, ValueError):
                ctx = None
            if isinstance(m.get("capabilities"), dict):
                caps = {("vision" if key == "image" else key): value
                        for key, value in m["capabilities"].items()
                        if key in ("vision", "image", "tools", "reasoning", "usage", "stream")
                        and type(value) is bool}
                STATE.DISCOVERED_CAPS[base_url, m.get("id", "?")] = caps
            out.append((m.get("id", "?"), ctx))
        if api != "anthropic" or not data.get("has_more"):
            return out
        cursor = data.get("last_id")
        if not cursor or cursor in seen:
            raise RuntimeError("Anthropic model listing returned an invalid pagination cursor")
        seen.add(cursor)
    raise RuntimeError("Anthropic model listing exceeded maximum pagination limit")


def fetch_models_detail(name: str, force: bool = False) -> tuple:
    """Return (models, error). Stale cache remains usable on fetch failure."""
    now = time.monotonic()
    hit = STATE._MODELS_CACHE.get(name)
    if hit and not force and now - hit[0] < MODELS_TTL:
        return hit[1], ""
    try:
        cfg = STATE.PROVIDERS.get(name, {})
        args = (*provider_endpoint(name),)
        if _provider_api(cfg) == "anthropic":
            models = _get_models(*args, timeout=float(cfg.get("timeout", 10)), api="anthropic")
        elif cfg.get("timeout"):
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
    def __init__(self, pool_key, conn, resp, sock):
        self._key = pool_key
        self._conn = conn
        self._resp = resp
        self._sock = sock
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
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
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
    if host == "indiecode-worker.invalid":
        return key, provider_relay.WorkerConnection(timeout), False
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
    return _post_json(payload, url, {"Authorization": f"Bearer {api_key}"}, timeout)


def _post_json(payload: dict, url: str, api_headers: dict, timeout: float):
    parsed = urllib.parse.urlsplit(url)
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", **api_headers}
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or (parsed.hostname != "indiecode-worker.invalid"
                and any(os.environ.get(v) for v in (
                    "https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY")))):
        req = urllib.request.Request(url, data=body, headers=headers)
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            err_body = e.read() if e.fp is not None else b""
            raise _DetailedHTTPError(url, e.code, e.reason, e.headers, err_body) from None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    headers.update({"Connection": "keep-alive", "Content-Length": str(len(body))})
    for try_idx in range(2):
        key, conn, reused = _checkout_http_conn(parsed.scheme, parsed.hostname, port, timeout)
        try:
            conn.request("POST", path, body=body, headers=headers)
            sock = conn.sock
            resp = conn.getresponse()
            if resp.status >= 400:
                err_body = resp.read()
                ka = _KeepAliveResponse(key, conn, resp, sock)
                ka._release()
                raise _DetailedHTTPError(url, resp.status, resp.reason, resp.headers, err_body)
            return _KeepAliveResponse(key, conn, resp, sock)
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
    def post():
        return (_post(payload, base_url, api_key) if timeout == 600 else
                _post(payload, base_url, api_key, timeout))
    return _open_cancellable(post, abort_evt)


def _open_cancellable(open_response, abort_evt):
    """Open a request in a helper thread when cancellation can interrupt DNS/connect."""
    if abort_evt is None:
        return open_response()
    if abort_evt.is_set():
        raise KeyboardInterrupt
    result = queue.Queue(maxsize=1)

    def open_request():
        try:
            resp = open_response()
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
        prov, model_id = _resolve_model_target(model_ref)
        base_url, key = provider_endpoint(prov)
        if _provider_api(STATE.PROVIDERS[prov]) == "anthropic":
            models = _get_models(base_url, key, api="anthropic")
        else:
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


def _is_anthropic_retryable(err: Exception) -> bool:
    if isinstance(err, urllib.error.HTTPError):
        hint = err.headers.get("x-should-retry") if err.headers else None
        if hint in ("true", "false"):
            return hint == "true"
        if err.code == 409:
            return True
    if isinstance(err, ProviderError) and err.error_type == "api_error":
        return True
    return _is_retryable(err)


def _chat(messages: list, tools: list | None = None, retries: int = 3,
         stream: bool = True, model: str | None = None, abort_evt=None,
         runtime: RuntimeState | None = None):
    if runtime is None:
        runtime = RuntimeState.from_ref(model, abort_evt)
    if abort_evt is None:
        abort_evt = runtime.abort_evt
    base_url, api_key, model_id = runtime.base_url, runtime.api_key, runtime.model_id
    caps = runtime.model_capabilities
    if caps.get("stream") is False:
        stream = False
    if any(isinstance(m.get("content"), list) and any(
            isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
           for m in messages) and caps.get("vision") is False:
        raise ValueError(f"model '{model_id}' does not support image input")
    tools = tools if caps.get("tools") is not False else None
    native = runtime.api == "anthropic"
    cache_ttl = runtime.prompt_cache_ttl if runtime.prompt_caching else None
    if native:
        payload = _anthropic.build_payload(messages, tools, model=model_id, stream=stream,
                                           max_tokens=runtime.max_tokens, cache_ttl=cache_ttl)
    else:
        payload = {"model": model_id, "messages": messages, "stream": stream}
        if runtime.reasoning_effort and caps.get("reasoning") is not False:
            payload["reasoning_effort"] = runtime.reasoning_effort
        if stream and caps.get("usage") is not False:
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
    prompt_chars = _messages_raw_chars(messages)
    attempt = 0
    usage_fallback_done = False
    effort_fallback_done = False
    while attempt < max(1, retries):
        output = _StreamOutput(_stream_tui(abort_evt)) if native and stream else None
        try:
            if native:
                return _anthropic_chat(payload, runtime, abort_evt, output, cache_ttl, prompt_chars)
            if stream:
                return _stream_chat(payload, base_url, api_key, abort_evt=abort_evt,
                                    runtime=runtime, prompt_chars=prompt_chars)
            with _post_cancellable(payload, base_url, api_key, abort_evt, runtime.request_timeout) as resp:
                with _watch_abort(resp, abort_evt):
                    d = json.loads(resp.read())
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
            if getattr(e, "_partial_reply", False) or (output and output.written):
                e._partial_reply = True
                raise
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
            retryable = _is_anthropic_retryable(e) if native else _is_retryable(e)
            if attempt >= retries - 1 or not retryable or (output and output.written):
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


def _anthropic_chat(payload, runtime, abort_evt, output, cache_ttl, prompt_chars):
    url = runtime.base_url.rstrip("/") + "/messages"
    headers = _anthropic.headers(runtime.api_key)
    if output is not None:
        headers["Accept"] = "text/event-stream"

    def post():
        return _post_json(payload, url, headers, runtime.request_timeout)

    with _open_cancellable(post, abort_evt) as resp, _watch_abort(resp, abort_evt):
        if output is not None:
            try:
                reply, usage = _anthropic.read_stream(resp, output.write, ProviderError.from_payload)
            finally:
                output.finish()
        else:
            data = json.loads(resp.read())
            if data.get("error"):
                raise ProviderError.from_payload(data["error"])
            reply = _anthropic.parse_reply(data.get("content"), data.get("stop_reason"))
            usage = data.get("usage")
    _record_usage(runtime, _anthropic.normalize_usage(usage, cache_ttl), prompt_chars=prompt_chars)
    return reply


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


class _StreamOutput:
    def __init__(self, tui):
        self.tui = tui
        self.wrote_reasoning = False
        self.written = False
        self.wrote_stdout = False

    def write(self, content, reasoning):
        self.written = self.written or bool(content or reasoning)
        if content and STATE.RPC_SINK is not None:
            _emit({"type": "content_delta", "text": content})
            self.written = True
        if self.tui is not None:
            if content:
                self.tui.event_queue.put(("content", content))
            if reasoning:
                self.tui.event_queue.put(("reasoning", reasoning))
            self.written = self.written or bool(content or reasoning)
        elif not STATE.JSON_MODE:
            if content:
                if self.wrote_reasoning:
                    sys.stdout.write("\n")
                    self.wrote_reasoning = False
                sys.stdout.write(content)
                sys.stdout.flush()
                self.wrote_stdout = True
                self.written = True
            if reasoning and STATE.SHOW_REASONING:
                sys.stdout.write(dim(reasoning))
                sys.stdout.flush()
                self.wrote_reasoning = True
                self.wrote_stdout = True
                self.written = True

    def finish(self):
        if self.wrote_stdout:
            print()


def _stream_tui(abort_evt):
    tui = STATE.TUI
    return tui if tui is not None and abort_evt is tui.abort_event else None


def _read_stream_plain(resp, content_parts, reasoning_parts, tool_calls, tui=None,
                       abort_evt=None, usage_sink=None):
    output = _StreamOutput(tui)
    finished = False
    try:
        for raw in resp:
            if abort_evt is not None and abort_evt.is_set():
                raise KeyboardInterrupt
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue
            if data == "[DONE]":
                finished = True
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError as e:
                raise RuntimeError("malformed data in provider stream") from e
            content, rc = _accumulate_chunk(chunk, content_parts, reasoning_parts, tool_calls,
                                            usage_sink=usage_sink)
            choices = chunk.get("choices") or []
            if choices and choices[0].get("finish_reason"):
                finished = True
            output.write(content, rc)
    finally:
        output.finish()
    if abort_evt is not None and abort_evt.is_set():
        raise KeyboardInterrupt
    if not finished:
        if content_parts or reasoning_parts or tool_calls:
            raise RuntimeError("incomplete provider stream: missing completion marker")
        raise RuntimeError("empty stream response (connection dropped or server error)")


def _abort_watcher(resp, abort_evt, stop_evt):
    while not stop_evt.wait(0.05):
        if abort_evt.is_set():
            try:
                resp.close()
            except Exception:
                pass
            return


@contextmanager
def _watch_abort(resp, abort_evt):
    if abort_evt is None:
        yield
        return
    stop = threading.Event()
    threading.Thread(target=_abort_watcher, args=(resp, abort_evt, stop), daemon=True).start()
    try:
        yield
    except Exception as e:
        if abort_evt.is_set():
            raise KeyboardInterrupt from e
        raise
    finally:
        stop.set()
    if abort_evt.is_set():
        raise KeyboardInterrupt


def _read_stream_cancellable(resp, content_parts, reasoning_parts, tool_calls,
                             abort_evt, tui=None, usage_sink=None):
    with _watch_abort(resp, abort_evt):
        _read_stream_plain(resp, content_parts, reasoning_parts, tool_calls,
                           tui=tui, abort_evt=abort_evt, usage_sink=usage_sink)


def _read_stream_tui(resp, content_parts, reasoning_parts, tool_calls, tui, usage_sink=None):
    _read_stream_cancellable(resp, content_parts, reasoning_parts, tool_calls,
                             tui.abort_event, tui=tui, usage_sink=usage_sink)


def _stream_chat(payload: dict, base_url: str | None = None,
                 api_key: str | None = None, abort_evt=None, runtime=None,
                 prompt_chars: int = 0):
    if runtime is None:
        runtime = RuntimeState(base_url or "", api_key or "", payload.get("model", ""))
    if abort_evt is None:
        abort_evt = runtime.abort_evt
    base_url = runtime.base_url if base_url is None else base_url
    api_key = runtime.api_key if api_key is None else api_key
    content_parts, reasoning_parts = [], []
    tool_calls, usage_sink = {}, []
    tui = _stream_tui(abort_evt)
    try:
        with _post_cancellable(payload, base_url, api_key, abort_evt, runtime.request_timeout) as resp:
            if tui is not None:
                _read_stream_tui(resp, content_parts, reasoning_parts, tool_calls, tui,
                                 usage_sink=usage_sink)
            else:
                _read_stream_cancellable(resp, content_parts, reasoning_parts, tool_calls,
                                         abort_evt, usage_sink=usage_sink)
    except Exception as exc:
        if content_parts or reasoning_parts or tool_calls:
            exc._partial_reply = True
        raise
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


def chat(messages: list, tools: list | None = None, retries: int = 3,
         stream: bool = True, model: str | None = None, abort_evt=None,
         runtime: RuntimeState | None = None):
    from .workflows import BudgetError, check_budget
    runtime = runtime or RuntimeState.from_ref(model, abort_evt)
    from .models import record
    fallback = getattr(STATE, "FALLBACK_MODEL", None)
    for attempt in range(2):
        check_budget(runtime.model_id)
        before = runtime.usage.snapshot()
        started = time.monotonic()
        try:
            result = _chat(messages, tools, retries, stream, model, abort_evt, runtime)
        except Exception as exc:
            record(runtime, before, time.monotonic() - started, False)
            retryable = _is_anthropic_retryable(exc) if runtime.api == "anthropic" else _is_retryable(exc)
            if (not fallback or attempt or getattr(exc, "_partial_reply", False)
                    or not retryable or runtime.usage.snapshot() != before):
                raise
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            _log(f"[provider unavailable, switching this request to {fallback}]")
            runtime = RuntimeState.from_ref(fallback, abort_evt or runtime.abort_evt, session=runtime.session)
            continue
        record(runtime, before, time.monotonic() - started, True)
        if any(getattr(STATE, "BUDGET", ())) and runtime.usage.snapshot()["total_tokens"] <= before["total_tokens"]:
            STATE.BUDGET_FAILURE = "provider omitted usage, cannot continue a metered run"
            raise BudgetError(STATE.BUDGET_FAILURE)
        check_budget(runtime.model_id, after=True)
        return result


__all__ = [
    n for n in globals()
    if not n.startswith("__") and n not in {
        "http", "io", "json", "os", "queue", "random", "re", "shlex", "socket",
        "ssl", "subprocess", "sys", "threading", "time", "urllib",
        "ThreadPoolExecutor", "contextmanager", "dataclass", "field", "Path", "_anthropic",
        "STATE", "_emit", "_env", "_log", "_redact", "dim", "write_private_json",
    }
]
