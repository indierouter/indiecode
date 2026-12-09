# indiecode (`ic`) v7.1

An independent, zero-dependency coding-agent harness (**stdlib-only Python**) for any OpenAI-compatible `/v1/chat/completions` endpoint — [indiecode.ai](https://indiecode.ai).

Source lives in the stdlib-only `indiecode/` package and bundles via `python3 tools/bundle.py` into a standalone single-file executable zipapp (`harness.py`). Also installable via `pip install .` (`pyproject.toml`).

Bring your own local model (vLLM, llama.cpp, Ollama, LM Studio) or cloud provider (OpenAI, Anthropic OpenAI-compat, OpenRouter, Groq, DeepSeek, Mistral, Together, Fireworks, Cerebras) with zero vendor lock-in.

---

## Security & Safety Model (Read This First)

`indiecode` is designed for **developer ergonomics and transparent guardrails — NOT OS-level sandboxing**:

1. **Shell guards are speed-bumps, not containment**: Layer-0 regex/token checks in `edit` mode catch common footguns (`rm -rf /`, `git reset --hard`, `git push --force`, `curl | sh`, `sudo`, nested `sh -c`, system-dir writes) and prompt for confirmation. Shell syntax is inherently bypassable; **if you run untrusted prompts or untrusted repositories, run `ic` inside a container or VM.**
2. **Plugins, project MCP servers, and hooks execute arbitrary code**: Project-level `.indiecode/mcp.json`, `.indiecode/plugins/*.py`, and `.indiecode/hooks.json` are **disabled by default** until you explicitly trust the directory (`--trust` for one session, `/trust` to persist). Skills (`SKILL.md`) are data-only, but untrusted project skills are labeled `UNTRUSTED project skill` (prompt-injection exposure).
3. **Git checkpoints capture untracked non-ignored files**: Before each turn inside a git repo, `git add -A` snapshots modified, staged, and untracked non-ignored files to a private ref (`refs/indiecode/<session>/...`) using a scratch index. Keep credentials in `.gitignore`, or disable checkpoints with `--no-checkpoint` / `INDIECODE_CHECKPOINTS=0`.
4. **API keys are stripped from `bash` subprocesses** by default (including all configured provider `api_key_env` variables); opt in to inheriting them with `INDIECODE_BASH_INHERIT_KEYS=1`.
5. **Protected paths**: Writes/edits to `~/.indiecode` (or `~/.my-harness`), `~/.ssh`, `~/.aws`, `~/.gnupg`, shell rc files, and system directories require confirmation in `edit` mode. `@file` references inside project `AGENTS.md` are confined to the project directory.
6. **Codemode is capability-gated, not an OS sandbox**: Scripts cannot import modules or access dunder internals; they reach the workspace only through `tools.*` calls, which enforce the same permissions, plan mode, hooks, file locks, and stale-file guards as normal tool calls. **Codemode scripts can call `bash` (and other tools)**, so "no direct filesystem access" means no *direct* file APIs — not containment. Treat codemode as a convenience for orchestration, not a security boundary.

---

## Quick Start

```bash
ic                                      # full-screen TUI (readline REPL if piped)
ic "fix the failing tests"              # one-shot
ic --resume                             # resume latest session
ic --json "summarize this repo"         # JSONL event stream
ic --plan                               # read-only plan mode
ic --effort high                        # set reasoning_effort (none|low|medium|high)
ic --codemode only                      # expose ONLY codemode (saves schema tokens with large MCPs)
ic --provider openai -m gpt-4o          # select a configured provider
ic --serve --host 127.0.0.1 --port 8080 # headless REST/SSE agent server (isolated worker processes)
ic -m @openrouter:anthropic/claude-sonnet-4 --base-url URL
ic --help                               # all CLI flags
```

---

## Key Features

### Full-Screen Terminal UI (Zero Dependencies)
- **Diff-based cell renderer**: flicker-free streaming, terminal capability fallback (truecolor → 256 → 16 → none), `NO_COLOR` respected.
- **Native mouse selection**: uses Alternate Scroll Mode (`?1007h`) so click-and-drag selects text natively while mouse wheel still scrolls.
- **Interactive Provider & Model Picker (`Ctrl-P`)**: centered searchable modal with `[Providers]` and `[Models]` tabs, live filtering, async background refresh (`Ctrl-R`), and status badges (`● active`, `★ default`, `✓ ready`, `✗ KEY_ENV`).
- **Single-Enter Slash Dropdown & `@file` Completion**: typing `/` lists commands (Enter executes complete commands immediately; Tab completes); typing `@` opens fuzzy repo file completion plus defined subagent profiles (`@researcher`).
- **Image Input**: attach images via `@path/to/image.png`, drag-and-drop / paste an image path (`file://` or quoted), or paste a PNG directly from the clipboard with **`Ctrl-V`** / `/paste` (`wl-paste`, `xclip`, or `pngpaste`).
- **Colorized Tool Cards & Diffs (`Ctrl-O`)**: live spinners while running, green `✓` / red `✗` on finish, colored unified diffs (`+`/`-`/`@@`), and `Ctrl-O` to expand/collapse full output.
- **Composer & Clipboard**: `Alt-Enter` for multi-line prompts, **`Ctrl-G`** to compose in `$EDITOR`, persistent input history (`Alt-P` / `Alt-N` / `Ctrl-N`), and OSC-52 `/copy [last|code]` clipboard support (works over SSH).
- **Header & Footer**: right-aligned git branch + dirty `*` badge, human-readable context bar (`███░░░░░ 38% (1M)`), live tok/s, API usage/cost, thinking effort indicator, and pinned live `todo` bar.
- **Inline working spinner**: pi-style `⠋ working · thinking (3s)` / `⠋ working · edit (4s)` badge embedded in the prompt separator line.
- **Mid-turn steering & abort**: type while a turn is running to queue steering messages between rounds; `Ctrl-C` aborts streaming or running subprocesses (process-group SIGTERM→SIGKILL).

### Tools & Agent Runtime
- **Core tools**: `read` (line-numbered, binary detection, `outline=true` class/function outline), `write` & `edit` (batched exact + pi-style fuzzy fallback, CRLF-preserving, capped unified diff preview, inline `.py` syntax check, stale-file detection, closest-match hint on failure), `bash` (streaming output, 64 MiB spool cap, process-group cancellation, `background=true`), `search` (`rg`/`grep`, `before`/`after`/`files_only`/`format="json"`), `ls`.
- **Background jobs (`jobs`)**: `bash(background=true)` starts long-running servers/watchers; `jobs(action="list"|"read"|"kill", job_id=...)` inspects or stops them (cleaned up on exit).
- **Context & memory**: two-stage compaction (free tool-result pruner + LLM summarization with deterministic fallback, active `todo` preservation, exact recent-tail replay on `--resume`), hierarchical instructions (`~/.indiecode/INDIECODE.md` → `AGENTS.md`/`PI.md`/`CLAUDE.md` → `.indiecode/MEMORY.local.md` with `@file` expansion), and curatable `user`/`project` scoped `memory` tool.
- **Parallel subagents (`task` + `/agents`)**: profiles in `~/.indiecode/subagents.json`, model routes in `models.json`, admission semaphore (`MAX_ACTIVE_SUBAGENTS=8`), realpath file locks, per-agent scratch dirs, and per-agent TUI transcript views. Tag a profile directly from the main prompt with `@<agent> <task>`.
- **Introspection & undo**: `session_info` (model, provider, context %, mode, effort, git branch, active jobs/subagents) and `revert` (restore working tree to a prior git checkpoint, non-destructive).
- **Extensibility & hot reload**: stdio + HTTP/SSE MCP servers (`mcp.json`), Agent-Skills `SKILL.md`, Python plugins (`plugins/*.py`), declarative shell hooks (`hooks.json`), and transactional `/reload [all|mcp|skills|plugins|hooks|instructions|agents|providers|theme]`.
- **Git safety net**: pure-plumbing auto-checkpoints (`refs/indiecode/...`) that never touch `HEAD`, index, or stash; `/rewind [list|N] [hard]` (with pre-rewind safety snapshot) and `/changes`.

### Codemode (Programmatic Tool Orchestration)
`codemode` lets the model write a **capability-gated Python script** that calls session tools in loops or in parallel and filters large results before returning distilled output—saving round-trips and context tokens.

```python
# @options: {"timeout": 60}
batch = parallel([("read", {"path": p}) for p in ["a.py", "b.py", "c.py"]])
hits = []
for item in batch:
    for ln in item["output"].splitlines():
        if "TODO" in ln:
            hits.append(ln)
console.log("found", len(hits))
store("todo_count", len(hits))
return hits[:20]
```

- **Globals**: `tools.<name>(**kwargs)` (e.g. `tools.search(pattern="TODO", format="json")`), `tools.try_call(name, **kwargs)`, `parallel([(name, args), ...])`, `text(val)` / top-level `return val`, `log(...)` / `console.log(...)`, `store(k, v)` / `load(k)`, `ALL_TOOLS`, `search_tools(query)`, `describe_tool(name)`, `json`, `re`, `math`, `difflib`.
- **Safety**: no `import`, no dunder access, no direct filesystem/network access; all tool calls go through the normal permission/hook pipeline. Scripts time out (default 120s), and at most 2 scripts run concurrently.
- **Store**: small JSON values persist across `codemode` calls and across `--resume` (committed only on script success).
- **Modes**: `/codemode on` (default, alongside regular tools), `/codemode only` (expose only codemode—saves schema tokens with large MCP toolsets), `/codemode off`.

### Lifecycle Hooks (`/hooks`)
Register hooks in Python plugins (`reg.add_hook(...)`) or declaratively in `~/.indiecode/hooks.json` / `.indiecode/hooks.json` (trusted projects):

| Event | When it fires | Effect |
|---|---|---|
| `on_user_prompt` | Before each user turn | Inject context or block the prompt |
| `on_turn_start` | At the start of each turn | Observe/log |
| `pre_tool` | Before each tool call | Deny or allow |
| `post_tool` | After each tool call | Rewrite/annotate results |
| `on_turn_end` | When the model stops calling tools | Request a bounded follow-up (e.g. run tests) |
| `on_compact` | During context compaction | Append preserved state to the summary |

Example `hooks.json`:
```json
{
  "on_turn_end": [{"command": "pytest -q", "on_fail_continue": true}],
  "post_tool": [{"match": "^edit$", "command": "ruff check ."}]
}
```

---

## Slash Commands

`/providers` · `/models` · `/model` · `/effort` · `/think` · `/mode` · `/perms` · `/trust` · `/agents` · `/mcps` · `/skills` · `/hooks` · `/codemode` · `/reload` · `/sessions` · `/rewind` · `/changes` · `/copy` · `/paste` · `/compact` · `/init` · `/about` · `/new` · `/quit`

---

## Configuration

`INDIECODE_*` environment variables are primary; legacy `HARNESS_*` variables are still read as fallbacks.

| Env var | Default | Purpose |
|---|---|---|
| `INDIECODE_HOME` | `~/.indiecode` (fallback `~/.my-harness`) | Root for all state, config, sessions, spool, plugins, skills |
| `INDIECODE_PROVIDER` | `env` (or default in `providers.json`) | Active provider |
| `INDIECODE_BASE_URL` | `http://localhost:8013/v1` | Default OpenAI-compatible API endpoint |
| `INDIECODE_MODEL` | `Qwen/Qwen4-35B-A3B` | Default model ID or `@provider:model` |
| `INDIECODE_API_KEY` | `ollama` | API key for the implicit `env` provider |
| `INDIECODE_EFFORT` | *(model default)* | `none`, `low`, `medium`, `high`, or `xhigh` (`reasoning_effort`) |
| `INDIECODE_CODEMODE` | `on` | `on`, `only`, or `off` |
| `INDIECODE_MODE` | `edit` | Permission mode: `plan`, `edit`, or `yolo` |
| `INDIECODE_MAX_ROUNDS` | `60` | Maximum tool-call loop iterations per user turn |
| `INDIECODE_CONTEXT_TOKENS` | auto-detected | Override context window size |
| `INDIECODE_CHECKPOINTS` | `1` | Set to `0` to disable automatic git checkpoints |
| `INDIECODE_GC_DAYS` | `0` | Auto-GC sessions/spool older than N days on startup (`0` = manual `/sessions gc`) |
| `INDIECODE_GC_MAX_SESSIONS` | `0` | Optional max session count retained during GC (`0` = unlimited) |
| `INDIECODE_GC_MAX_BYTES` | `0` | Optional max byte cap per state dir during GC (`0` = unlimited) |
| `INDIECODE_BASH_INHERIT_KEYS` | `0` | Set to `1` to pass provider API keys into `bash` subprocesses |
| `INDIECODE_COLOR` | auto | `truecolor`, `256`, `16`, or `none` (`NO_COLOR` respected) |

State files live under `$INDIECODE_HOME`: `providers.json`, `models.json`, `subagents.json`, `permissions.json`, `trust.json`, `pricing.json`, `theme.json`, `mcp.json`, `hooks.json`, `INDIECODE.md`, `memory/MEMORY.md`, `sessions/*.jsonl`, `spool/`, `history`, `skills/`, `commands/*.md`, `plugins/`.

### Provider Credentials (`providers.json`)

Avoid storing plaintext API keys on disk — prefer `api_key_env` or `api_key_command` (executed with `shell=False`, 10s timeout, cached per process, and redacted from logs; precedence: `api_key_env` > `api_key_command` > `api_key`):

```json
{
  "providers": {
    "fireworks": {
      "base_url": "https://api.fireworks.ai/inference/v1",
      "api_key_command": ["op", "read", "op://Private/Fireworks/api_key"]
    }
  }
}
```

### Project Trust (`/trust`)

`/trust` records SHA-256 hashes of `.indiecode/{mcp.json,hooks.json,plugins/*.py}` so any later edit to code-executing project files invalidates trust until re-approved. Use `/trust ttl <days>` for time-bounded grants, `/trust revoke` to untrust the current repo, and `/trust prune` to remove expired or nonexistent entries.

---

## Testing & Bundling

```bash
python3 tests/run_all.py          # full offline suite (core + TUI + integration + server + PTY smoke)
python3 tests/test_core.py        # core unit/regression tests
python3 tests/test_tui.py         # TUI unit/regression tests
python3 tests/test_integration.py # HTTP/SSE/MCP/multimodal integration tests
python3 tests/test_server.py      # headless server + SDK + worker isolation tests
python3 tools/bundle.py --check   # rebuild standalone harness.py zipapp and verify
```
