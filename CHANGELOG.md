# Changelog

## 9.0

### Upgrade notes from 8.0

- Rebuild the server worker image as `indiecode:9.0`. Existing line-based server credentials are supported. Optional [scoped access](docs/server.md) requires a Docker sandbox and a separate access file.
- Local usage counters are saved by provider and model in `inference.sqlite`. Set `INDIECODE_METRICS=0` to opt out. The counters contain no prompt or reply text.
- The new command names in `ic --help` are reserved in the first argument position. Use `ic run --stdin` for arbitrary literal input. Check custom `models.json` entries named `plan`, `review` or `run` as they can select a provider for that command.
- Tool results pass through credential filtering before entering model context. Review [policy settings](docs/policy.md) before selecting `INDIECODE_ENVIRONMENT=production` or enabling signature enforcement. Existing Markdown memory and session journals remain supported.

### Workflows

- [Durable jobs](docs/jobs.md) provide delayed execution, retries for plans, explicit resume, cancellation, deadlines, per-attempt logs and OpenTelemetry trace files. One-shot runs support usage budgets and bounded repair turns after verification failure.
- [Developer tools](docs/developer.md) add language server queries, an incremental dependency index, related test suggestions and interactive Git approvals. [Teams](docs/team.md) run dependency graphs in private worktrees and produce reviewable patches.
- [Linux and infrastructure commands](docs/ops.md) collect operator diagnostics and preview configuration transactions. Approved changes support backups, validation, service reload, health checks and restoration.
- [Model diagnostics, evaluations and structured notes](docs/insights.md) help select providers, compare tool use and retrieve project decisions. Provider failover and semantic recall are opt-in.
- [Terminal and editor workflows](docs/ui.md) include searchable panels, session branching, shell access through tool permissions, and local VS Code and Neovim clients.
- Release packaging checks wheel contents and emits a CycloneDX inventory with file hashes alongside the verified executable, wheel and source archive.

## 8.0

### Upgrade notes from 7.1

- Host servers now require a Docker worker image by default. Build it with `docker build -t indiecode:8.0 .` or explicitly use `--sandbox process` for trusted workloads. The service image, Compose and Kubernetes use process workers inside an existing container.
- Docker workers support model access via a per-run Unix socket, checkpoint diffs, file rewind and [reviewed plugins, hooks and MCP servers](docs/docker-extensions.md). Configure a bridge only when the worker needs general network access.
- Non-loopback server binds now require a bearer key file. Configure `INDIECODE_SERVER_API_KEY_FILE` on the server and `INDIECODE_SERVER_API_KEY` on clients. Keep provider credentials separate. Workers no longer auto-commit changes to your branch.
- The built-in `anthropic` provider uses native Messages. Custom provider entries still use OpenAI Chat Completions by default. See [provider configuration](docs/anthropic.md) for compatibility settings, prompt caching and usage accounting.
- Piped `ic --json` reads one multiline request. Automation should check the terminal event and exit status. Invalid permission files and unsupported server settings now fail explicitly.
- Project trust covers `.indiecode/config.json`. Review changes to that file before renewing trust. Existing file-only checkpoints remain available. Full rewind requires a new checkpoint that records a conversation boundary.

### Workflows

- Added `run`, `plan`, `review`, `doctor`, `inspect`, `verify`, operator-approved `change`, and [bidirectional JSONL RPC](docs/automation.md). Trusted projects can require a verification command before turn success.
- Added [conversation and working tree rewind](docs/rewind.md), private backup sessions, atomic file replacement, stale-write checks, bounded shell logs, cancellable tool execution and correlated tool results.
- Improved provider selection, credential history filtering, terminal recovery, context compaction and subagent limits.
- Added [Docker worker isolation and resource controls](docs/server.md), authenticated metrics, probes, bounded queues, graceful shutdown, reconnectable event streams and SDK failure reporting.
- Updated Compose, Kubernetes, GitHub Actions and GitLab CI. The executable bundle is reproducible and can be checked without rewriting it.
