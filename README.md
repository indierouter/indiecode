# indiecode (`ic`) v9.0

A Python coding agent for OpenAI-compatible Chat Completions and native Anthropic Messages. The CLI, terminal UI, SDK and server run on the Python standard library. Choose a local endpoint such as vLLM, llama.cpp, Ollama or LM Studio, or configure a cloud provider.

[What's new in 9.0](CHANGELOG.md) · [Automation and RPC](docs/automation.md) · [Rewind](docs/rewind.md) · [Anthropic and caching](docs/anthropic.md) · [Server and Docker workers](docs/server.md)

## Before running an agent

- **Local tools run with your OS permissions.** Edit mode asks before many destructive shell commands and writes to sensitive paths. Shell checks are best-effort. Use a separate VM or isolated container when the repository or prompts are untrusted. CodeMode uses the same tool permissions and can call the shell.
- **Review extensions before granting trust.** Project plugins, MCP servers, shell hooks and automatic verification can run code. Use `--trust` for the current invocation or `/trust` to persist approval. Use `--no-extensions` to skip plugins, hooks, MCP and project verification. Project instructions and skills can still affect the model.
- **Protect credentials and sessions.** Shell tools strip configured provider key variables by default. `INDIECODE_BASH_INHERIT_KEYS=1` opts in to sharing them. Commands can still access files and other environment variables available to your account.
- **Keep secrets out of Git checkpoints.** Before edit and yolo turns, a scratch index snapshots the working tree including untracked, non-ignored files under `refs/indiecode/`. Use `--no-checkpoint` or `INDIECODE_CHECKPOINTS=0` to disable snapshots. Plan mode skips them.
- **Choose an isolation policy.** Host servers default to per-run Docker containers and fail closed if Docker is unavailable. The default model relay reaches local or remote providers without granting general network access. For trusted workloads, `ic --serve --sandbox process` explicitly shares the server account and filesystem. See [worker configuration](docs/server.md#docker-workers-on-a-linux-host).

---

## Quick Start

Use Python 3.10 or newer. Run `python3 -m pip install .` in a virtual environment, or use `./ic` from this checkout. The executable `./harness.py` works on its own. Start with `ic doctor` to check your configuration offline. For model-backed commands, set `INDIECODE_BASE_URL` and `INDIECODE_MODEL` to match your endpoint.

```bash
ic                                      # full-screen TUI, or readline fallback
ic "fix the failing tests"              # one-shot
ic --resume                             # resume latest session
ic --json "summarize this repo"         # JSONL event stream
ic --plan                               # read-only plan mode
ic --effort high                        # set reasoning_effort (none|low|medium|high)
ic --codemode only                      # expose ONLY codemode (saves schema tokens with large MCPs)
ic --provider openai -m gpt-4o          # select a configured provider
docker build -t indiecode:9.0 .         # prepare the worker image on the server host
ic --serve --host 127.0.0.1 --port 8080 # headless REST/SSE agent server
ic -m @openrouter:anthropic/claude-sonnet-4 --base-url URL
ic --help                               # all CLI flags
```

---

## Everyday workflows

### Choose a workflow

| Goal | Start here | Guide |
|---|---|---|
| Run an unattended review | `ic run --background --plan "Review the migration"`, then `ic jobs` | [Durable jobs](docs/jobs.md) |
| Inspect dependencies and tests | `ic repo tests src/app.py` | [Index, LSP and interactive Git](docs/developer.md) |
| Coordinate changes in isolated Git worktrees | `ic team --plan "Design the new endpoint"` | [Team workflows](docs/team.md) |
| Investigate a host or service | `ic ops health` or `ic ops service nginx` | [Linux operations](docs/ops.md) |
| Inspect deployments and pipelines | `ic infra --help` | [Infrastructure diagnostics](docs/ops.md#infrastructure-diagnostics) |
| Manage workspace restrictions | `ic policy show` | [Profiles, grants, signatures and auditing](docs/policy.md) |
| Evaluate a model or retrieve notes | `ic models health`, `ic eval regression --list`, `ic knowledge list` | [Models and knowledge](docs/insights.md) |
| Work interactively | `/palette`, `/files`, `/branch`, `/context`, `/status` | [Terminal and editor clients](docs/ui.md) |

### Local diagnostics and checks

These commands work without a running model. They skip plugins, hooks and MCP servers.

```sh
ic doctor --json
ic inspect system
ic inspect memory --json
ic inspect disk --cwd /var
ic inspect services
ic verify --command 'python3 tests/run_all.py' --timeout 300
ic change --help
```

- `doctor` checks executables, state permissions, configuration and the selected model name. It does not contact the provider or run credential commands. Warnings alone return success.
- `inspect` defaults to system, memory and disk counters. Linux memory figures come from `/proc/meminfo` and can reflect the host inside a container. Disk figures cover the filesystem containing the workspace. Only `inspect services` invokes `systemctl`. It reports a count and up to 100 failed service names. A successful query can report failed services.
- `verify` runs your explicit shell command in the workspace under the usual shell permission rules. Use it only with commands you trust. Bash is preferred, with a POSIX shell fallback. Noninteractive runs decline requests that need confirmation.

Use [`ic change`](docs/automation.md#interactive-operator-changes) to preview an administrator change with a check and a rollback command. Execution requires explicit approval in a terminal.

### Code review and automation

```sh
ic review --staged "Look for migration risks"
ic review --base origin/main --json
git diff -- src/ | ic review --stdin
ic plan --no-extensions --cwd ./work "Explain the deployment"
ic run --prompt-file request.txt --max-rounds 12 --json
ic run --verify 'python3 tests/run_all.py' --verify-timeout 300 "Fix the failing test"
printf 'Explain the failure.\nSuggest a regression test.\n' | ic --json
ic run --resume SESSION_ID "Continue with the proposed fix"
```

`ic review` sends the unstaged Git diff by default. Use `--staged` for the index, `--base REF` for the working tree compared with a commit, or `--stdin` for a supplied patch. Git diffs omit untracked files. Empty patches and patches over 256 KiB are rejected. Review uses plan mode and disables plugins, hooks and MCP servers. Other plan runs can still load extensions unless you pass `--no-extensions`. Project instructions and read tools can provide additional context to the model.

Piped `ic --json` reads one multiline request. Use `--stdin` to request this explicitly. Prompts from stdin and `--prompt-file`, and all review patches, treat `@file` as literal text. A foreground positional prompt supports attachments including `@"path with spaces.txt"`. Background jobs use literal prompts. `--cwd` sets the workspace. Prompt file paths are relative to the invoking directory.

Agent runs with `--json` emit one JSON object per line. Save `session_id` from the `session` event to resume later. Match `tool_call` and `tool_result` by `tool_call_id`. A successful turn ends with `done` after any requested verification passes. A successful review means the review ran, even when the model reported findings. Diagnostics from `doctor --json` and `inspect --json` are single objects.

| Exit | Meaning for one-shot runs |
|---|---|
| 0 | Completed, including any required check |
| 1 | Runtime, input file, provider or diagnostic failure |
| 2 | Invalid usage, startup configuration or missing prompt |
| 3 | Blocked prompt or permission denied for verification |
| 4 | Verification failed or timed out |
| 6 | Tool round limit reached |
| 7 | Usage or cost budget exhausted, or metering unavailable |
| 130 | Interrupted |

For continuous use, configure [automatic verification](docs/automation.md#required-project-checks) with `verify_cmd` in a trusted `.indiecode/config.json`. For editor integrations, `ic --rpc` keeps a session open for JSONL prompts, steering, status, abort and streamed results. See the [protocol examples](docs/automation.md#bidirectional-jsonl).

### State, recovery and deployment

File writes and edits stage replacements in the target directory and check for stale content. The directory must be writable. Replacing one name of a hard-linked file leaves the other names pointing at the old content. Checkpoints cover the working tree and leave the Git index and branch unchanged. Review `/changes` before committing. Normal rewind keeps files created later. Hard rewind can delete them after confirmation and requires a safety checkpoint.

Session journals, spool files, model inputs and command output can contain sensitive data. New state directories and private files default to modes `0700` and `0600`. Keep the state directory private, including existing files. Only enter provider keys through the credential prompt or provider configuration.

Use [`/rewind --full N`](docs/rewind.md) to restore the working tree and conversation to a paired checkpoint. The confirmation saves a resumable backup of the conversation.

See the [server and deployment guide](docs/server.md) for the SDK, authentication, Docker Compose, Kubernetes, metrics and shutdown behavior. **Non-loopback binds require a server key file**. Use separate server and provider credentials. Docker workers support Git checkpoint diffs, file rewind and [reviewed extensions](docs/docker-extensions.md). The Compose and Kubernetes examples run subprocesses inside the service container. Give server access only to trusted operators.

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
- **Safety**: no `import`, no dunder access, no direct filesystem/network access; all tool calls go through the normal permission/hook pipeline. Scripts have a cooperative deadline (default 120 seconds), a limit of 256 nested tool calls and a concurrency limit of two scripts. A blocking operation may outlast the deadline.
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

`/trust` records SHA-256 hashes of `.indiecode/{mcp.json,hooks.json,config.json,plugins/*.py}` so any later edit to code-executing project files invalidates trust until re-approved. Use `/trust ttl <days>` for time-bounded grants, `/trust revoke` to untrust the current repo, and `/trust prune` to remove expired or nonexistent entries.

---

## Testing & Bundling

```bash
python3 tests/run_all.py          # full offline suite (core + TUI + integration + server + PTY smoke)
python3 tests/test_core.py        # core unit/regression tests
python3 tests/test_tui.py         # TUI unit/regression tests
python3 tests/test_integration.py # HTTP/SSE/MCP/multimodal integration tests
python3 tests/test_server.py      # headless server, SDK and worker lifecycle
python3 tests/test_v8.py          # RPC, automatic verification and operator approvals
python3 tools/bundle.py           # rebuild harness.py after changing the package
python3 tools/bundle.py --check   # check for drift and run both entrypoints without rewriting
```

Run the optional container tests on a Linux Docker host with cgroup v2. The Kubernetes smoke test uses a disposable namespace on a local kind cluster, a scripted model Service, a generated test key, both PVCs, authenticated server requests and a review Job. Pass an existing local test cluster name.

```sh
docker build -t indiecode:9.0 .
for suite in test_sandbox test_provider_relay test_docker_git test_docker_extensions; do
  TEST_DOCKER_IMAGE=indiecode:9.0 python3 "tests/$suite.py" || break
done
tests/k8s_smoke.sh my-test-cluster
```

The [hosted Anthropic smoke test](docs/anthropic.md#hosted-smoke-check) requires an API key and may incur charges. It runs only when invoked explicitly.

For local release packaging, install the development tool `build`, then run `python3 tools/release.py`. The script checks bundle freshness, builds a wheel from the source distribution, compares its Python sources with the checkout and writes the wheel, source archive, executable zipapp, CycloneDX wheel inventory and SHA-256 checksums to `dist/`. This command does not publish anything.
