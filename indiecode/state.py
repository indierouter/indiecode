"""Single shared runtime state, constants, and logging/redaction helpers.

All modules in `indiecode` read and write `STATE` directly, avoiding
cross-module global duplication, `_CONFIG` callback dicts, and module-proxy
hacks.
"""
import json
import os
import re
import sys
import threading
import unicodedata
from pathlib import Path
from .execution_context import _NON_SECRET_PLACEHOLDERS

__version__ = "9.0"
APP_NAME = "indiecode"

MAX_LINES = 2000              # truncation: max lines kept
MAX_BYTES = 50 * 1024         # truncation: max bytes kept
BASH_TIMEOUT = 120            # default seconds
CONTEXT_FILES = ("AGENTS.md", "PI.md", "CLAUDE.md")
MEMORY_MAX_BYTES = 16 * 1024   # cap on memory auto-loaded into the prompt
PRUNE_THRESHOLD = 8192         # chars: tool results above this get pruned
PRUNE_HEAD = 4096
PRUNE_TAIL = 1024
MAX_ACTIVE_SUBAGENTS = 8       # admission limit
SPOOL_MAX_BYTES = 64 * 1024 * 1024  # per-command disk cap
OUTPUT_QUEUE_LIMIT = 200       # display chunks may drop; final results stay intact
LOOP_REPEAT_LIMIT = 3          # same tool+args N times -> inject reminder
REASONING_EFFORT_LEVELS = ("none", "low", "medium", "high", "xhigh")

# Pre-seeded provider catalog: OpenAI-compatible and native endpoints with
# conventional API-key env vars. User entries in providers.json override
# same-named builtins; save_providers() never writes builtins back out.
BUILTIN_PROVIDERS = {
    "openai":     {"base_url": "https://api.openai.com/v1",
                   "api_key_env": "OPENAI_API_KEY"},
    "anthropic":  {"base_url": "https://api.anthropic.com/v1", "api": "anthropic",
                   "api_key_env": "ANTHROPIC_API_KEY"},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1",
                   "api_key_env": "OPENROUTER_API_KEY"},
    "groq":       {"base_url": "https://api.groq.com/openai/v1",
                   "api_key_env": "GROQ_API_KEY"},
    "deepseek":   {"base_url": "https://api.deepseek.com/v1",
                   "api_key_env": "DEEPSEEK_API_KEY"},
    "mistral":    {"base_url": "https://api.mistral.ai/v1",
                   "api_key_env": "MISTRAL_API_KEY"},
    "together":   {"base_url": "https://api.together.xyz/v1",
                   "api_key_env": "TOGETHER_API_KEY"},
    "fireworks":  {"base_url": "https://api.fireworks.ai/inference/v1",
                   "api_key_env": "FIREWORKS_API_KEY"},
    "cerebras":   {"base_url": "https://api.cerebras.ai/v1",
                   "api_key_env": "CEREBRAS_API_KEY"},
    "ollama":     {"base_url": "http://localhost:11434/v1",
                   "api_key": "ollama"},
    "lmstudio":   {"base_url": "http://localhost:1234/v1",
                   "api_key": "lm-studio"},
}


def _env(primary: str, legacy: str, default: str = "") -> str:
    val = os.environ.get(primary)
    if val is not None:
        return val
    val = os.environ.get(legacy)
    return val if val is not None else default


def _default_home() -> Path:
    explicit = os.environ.get("INDIECODE_HOME") or os.environ.get("HARNESS_HOME")
    if explicit:
        return Path(explicit)
    new_home = Path.home() / ".indiecode"
    legacy_home = Path.home() / ".my-harness"
    if not new_home.exists() and legacy_home.exists():
        return legacy_home
    return new_home


class AppState:
    """Single source of truth for all mutable harness configuration and runtime state."""

    def __init__(self):
        self.BASE_URL = _env("INDIECODE_BASE_URL", "HARNESS_BASE_URL", "http://localhost:8013/v1")
        self.MODEL = _env("INDIECODE_MODEL", "HARNESS_MODEL", "Qwen/Qwen4-35B-A3B")
        self.API_KEY = _env("INDIECODE_API_KEY", "HARNESS_API_KEY", "ollama")
        self.CWD = Path(_env("INDIECODE_CWD", "HARNESS_CWD", os.getcwd())).resolve()

        self.HARNESS_HOME = _default_home()
        self.INDIECODE_HOME = self.HARNESS_HOME
        self.SESSION_DIR = self.HARNESS_HOME / "sessions"
        self.SPOOL_DIR = self.HARNESS_HOME / "spool"
        self.MEMORY_DIR = self.HARNESS_HOME / "memory"
        self.MEMORY_FILE = self.MEMORY_DIR / "MEMORY.md"
        self.USER_INSTRUCTIONS = self.HARNESS_HOME / "INDIECODE.md"
        self.LOCAL_INSTRUCTIONS = self.CWD / ".indiecode" / "MEMORY.local.md"
        self.PERMISSIONS_FILE = self.HARNESS_HOME / "permissions.json"
        self.TRUST_FILE = self.HARNESS_HOME / "trust.json"
        self.SKILL_DIRS = [
            self.HARNESS_HOME / "skills",
            self.CWD / ".indiecode" / "skills",
            self.CWD / ".my-harness" / "skills",
        ]

        self.CONFIG_ERRORS = []

        def integer(name, default, minimum=0):
            try:
                value = int(_env("INDIECODE_" + name, "HARNESS_" + name, str(default)))
                if value >= minimum:
                    return value
            except ValueError:
                pass
            self.CONFIG_ERRORS.append(f"INDIECODE_{name} must be an integer >= {minimum}")
            return default

        self.MAX_TOOL_ROUNDS = integer("MAX_ROUNDS", 60, 1)
        self.SUBAGENT_MAX_TOOL_ROUNDS = integer("SUBAGENT_MAX_ROUNDS", 200, 1)
        self.CONTEXT_TOKENS = integer("CONTEXT_TOKENS", 0)
        self.COMPACTION_RESERVE = 4096
        self.COMPACTION_KEEP_RECENT = 8000
        self.SUBAGENT_CONTEXT_MAX = 8 * 1024
        self.TOKEN_CHARS_PER_TOKEN = 4.0  # calibrated from API usage.prompt_tokens

        self.CHECKPOINTS_ENABLED = _env("INDIECODE_CHECKPOINTS", "HARNESS_CHECKPOINTS", "1").lower() not in ("0", "false", "no")
        self.BASH_INHERIT_API_KEYS = _env("INDIECODE_BASH_INHERIT_KEYS", "HARNESS_BASH_INHERIT_KEYS", "0").lower() in ("1", "true", "yes")
        self.AUTO_GC_DAYS = integer("GC_DAYS", 0)

        self.MODE = _env("INDIECODE_MODE", "HARNESS_MODE", "edit")  # plan | edit | yolo
        self.SESSION_TRUST = False
        self.SESSION_CONFIG_HASH = None
        self.NO_EXTENSIONS = False
        self.STRICT_EXTENSIONS = False
        self.WORKER_MODE = False
        self.JSON_MODE = False
        self.RPC_SINK = None
        self.SHOW_REASONING = False
        self.REASONING_EFFORT = _env("INDIECODE_EFFORT", "HARNESS_EFFORT", "").lower()
        cm = _env("INDIECODE_CODEMODE", "HARNESS_CODEMODE", "on").lower()
        if cm not in ("on", "only", "off"):
            self.CONFIG_ERRORS.append("INDIECODE_CODEMODE must be on, only or off")
        self.CODEMODE = cm
        self.TUI = None

        # Provider / usage registries
        self.PROVIDERS: dict = {}
        self.USER_PROVIDERS: dict = {}
        self.PROVIDER_OVERRIDE = ""
        self.ACTIVE_PROVIDER = "env"
        self.ACTIVE_MODEL_OVERRIDE = ""
        self.DISCOVERED_CAPS: dict = {}
        self._MODELS_CACHE: dict = {}
        self._KEY_CMD_CACHE: dict = {}
        self.MODEL_PRICES_PER_M: dict = {
            "gpt-4o-mini": (0.15, 0.60),
            "gpt-4o": (2.50, 10.00),
        }
        self.GLOBAL_USAGE = None  # initialized to UsageStats() by providers.py
        self.MODEL_ROUTES: dict = {}

        # Permissions, trust, capabilities, subagents
        self.PERMISSIONS: dict = {}
        self.TRUST_STORE: dict = {}
        self.DENIAL_COUNT = 0
        self.TOOLS: dict = {}
        self.TOOL_SCHEMAS: list = []
        self.MCP_CONNECTIONS: list = []
        self.CAPABILITIES = None
        self.ALL_CAPABILITIES: list = []
        self.CAPABILITY_LOCK = threading.Lock()
        self.SYSTEM_PROMPT = ""
        self._registry = None
        self._INITIALIZED = False

        self.SUBAGENT_DEFS: dict = {}
        self.SUBAGENT_REGISTRY: dict = {}
        self.SUBAGENT_REGISTRY_LOCK = threading.Lock()

        # Rendering state
        self._COLOR_MODE = None

    def record_token_calibration(self, raw_chars: int, prompt_tokens: int):
        """Update chars-per-token EMA from observed API prompt_tokens."""
        if not isinstance(prompt_tokens, (int, float)) or prompt_tokens < 32 or raw_chars < 64:
            return
        observed = max(1.8, min(6.0, float(raw_chars) / float(prompt_tokens)))
        self.TOKEN_CHARS_PER_TOKEN = 0.65 * self.TOKEN_CHARS_PER_TOKEN + 0.35 * observed

    def reset_token_calibration(self):
        self.TOKEN_CHARS_PER_TOKEN = 4.0


STATE = AppState()


# --- redaction, logging, events, ANSI helpers ------------------------------

def _redact(text) -> str:
    """Remove configured credentials from diagnostics (skipping placeholder keys)."""
    out = str(text)
    secrets = [STATE.API_KEY, os.environ.get("INDIECODE_SERVER_API_KEY")]
    if STATE.PROVIDERS:
        secrets.extend(c.get("api_key") for c in STATE.PROVIDERS.values() if isinstance(c, dict))
        secrets.extend(os.environ.get(c["api_key_env"]) for c in STATE.PROVIDERS.values()
                       if isinstance(c, dict) and isinstance(c.get("api_key_env"), str))
    if STATE._KEY_CMD_CACHE:
        secrets.extend(STATE._KEY_CMD_CACHE.values())
    for secret in secrets:
        if (secret and isinstance(secret, str) and len(secret) >= 3
                and secret.lower() not in _NON_SECRET_PLACEHOLDERS):
            out = out.replace(secret, "[redacted]")
    return re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[redacted]", out)


def _log(msg: str):
    msg = _redact(msg)
    if STATE.JSON_MODE:
        _emit({"type": "log", "message": msg})
    elif STATE.TUI is not None:
        STATE.TUI.event_queue.put(("log", msg))
    else:
        print(msg, file=sys.stderr, flush=True)


def _emit(event: dict):
    if STATE.JSON_MODE:
        # Redact string values before encoding. Replacing bytes in the encoded
        # JSON could break framing or rewrite structural keys.
        def clean(value):
            if isinstance(value, str):
                return _redact(value)
            if isinstance(value, dict):
                return {k: clean(v) for k, v in value.items()}
            if isinstance(value, list):
                return [clean(v) for v in value]
            return value
        # Keep the event discriminator stable even if a key equals "done" or "log".
        payload = {k: v if k == "type" else clean(v) for k, v in event.items()}
        if STATE.RPC_SINK is not None:
            STATE.RPC_SINK(payload)
        else:
            print(json.dumps(payload), flush=True)


def _color_enabled() -> bool:
    return (not STATE.JSON_MODE and sys.stdout.isatty()
            and os.environ.get("NO_COLOR") is None
            and os.environ.get("TERM") != "dumb")


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _color_enabled() else text


def dim(t):     return _c("2", t)
def bold(t):    return _c("1", t)
def cyan(t):    return _c("36", t)
def green(t):   return _c("32", t)
def yellow(t):  return _c("33", t)
def red(t):     return _c("31", t)
def magenta(t): return _c("35", t)


MODE_COLOR = {"plan": yellow, "edit": green, "yolo": red}

_ANSI_RE = re.compile(
    r'\x1b(?:\[[0-9;?]*[ -/]*[@-~]'      # CSI sequences (colors, cursor, etc.)
    r'|\][^\x07\x1b]*(?:\x07|\x1b\\)'   # OSC sequences (titles, hyperlinks)
    r'|[@-Z\\-_])'                        # other two-char escapes
)


def strip_ansi(s: str) -> str:
    """Remove ANSI escape sequences from a string."""
    return _ANSI_RE.sub('', s)


def sanitize_display_text(text: str, single_line: bool = False) -> str:
    """Strip Unicode Cf format chars (bidi overrides like U+202E, zero-width
    chars) and C0/C1 control chars so model-supplied paths/commands cannot
    visually spoof confirmation prompts or TUI surfaces."""
    s = strip_ansi(str(text))
    if single_line:
        s = s.splitlines()[0] if s else ""
        s = re.sub(r"\s+", " ", s).strip()
    out = []
    for ch in s:
        if ch == "\n" and not single_line:
            out.append(ch)
            continue
        if ch == "\t" and not single_line:
            out.append("    ")
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cf", "Cc"):
            continue
        out.append(ch)
    return "".join(out)
