# Durable local jobs

On Linux and other POSIX hosts with flock, use a background job for a single unattended agent. Use [teams](team.md) to run a dependency graph in separate Git worktrees.

```sh
ic run --background --plan --idempotency-key review-42 --timeout 600 "Review the migration"
ic jobs
ic jobs show 1 --json
ic jobs follow 1
ic jobs artifacts 1 --json
ic jobs cancel 1
ic jobs resume 1
```

Replace 1 with the returned job ID. Submission returns immediately. Use `follow` for the current attempt's event stream and final job status. It exits successfully only for a completed job. Submission with the same key and specification returns the existing record. A conflicting specification fails.

- Background prompts are literal text. Jobs run without extensions and reject explicit trust, yolo, inline API keys and custom resume IDs. Use provider configuration or the worker's environment for credentials. Keep secrets out of the prompt, endpoint and verification commands.
- Jobs run under your account, in the actual workspace. Use `--plan` for read-only tools. Independent jobs can overlap, including in the same checkout. An idempotency key prevents duplicate submissions. It cannot make an external side effect safe to retry.
- The runtime limit defaults to 3,600 seconds per attempt. Use `--idle-timeout SECONDS` to stop after a period without events. Long inference without output can trigger this. Logs exceeding 64 MiB trigger cancellation. `--after SECONDS` defers the earliest start. `--retries 1` through `5` enables exponential backoff after ordinary failures of plan jobs only.
- An interrupted worker releases its lock when both the supervisor and agent have exited. The next inspection or queue scan marks the job interrupted. Inspect the worktree and any external state before using `resume`. Resumption follows the saved session if one was recorded and starts a new attempt. It cannot know whether an external command completed between two journal records.
- The private `$INDIECODE_HOME/jobs/` directory contains the SQLite queue including prompts, per-attempt JSONL logs and OpenTelemetry OTLP/JSON trace files. `artifacts` prints current file paths and SHA-256 sums. The trace contains job identifiers and status. Logs, spools, sessions and backups may contain sensitive output. Retain and protect them accordingly. No telemetry collector receives them automatically.

### Restart and scheduled work

A normal submission starts a detached supervisor. Use `--enqueue-only` with `--background` to leave execution to `ic jobs work`. This command picks up due queued jobs after restart, one at a time. `ic jobs work --once` handles at most one due job. Use the same state directory as submission. A restarted worker needs its own provider configuration and credentials. Specify `--model @provider:model` to pin the target. The selected policy environment travels with the job.

The [systemd user service and weekly timer examples](../examples/systemd/) assume a user install at `~/.local/bin/ic`. Adjust paths and the review prompt before installing. For a recurring review, install all three files in `~/.config/systemd/user/` and run the following commands as your normal user.

```sh
systemctl --user daemon-reload
systemctl --user enable --now indiecode-jobs.service indiecode-maintenance.timer
systemctl --user list-timers indiecode-maintenance.timer
```

### Verification and budgets

```sh
ic run --max-rounds 10 --max-tokens 50000 --verify 'python -m unittest' --repair-attempts 1 "Fix the failing test"
```

Repairs are opt-in, require an explicit verification command and stop after at most five additional turns. Each turn uses the same command and includes a bounded, filtered tail of the failure output. Use checks that are safe to rerun. Shell permissions apply each time.

`--max-tokens` counts reported input and output across the invocation. `--max-cost-usd` requires model rates in the pricing table. A missing usage report, unpriced model under a cost limit, or exceeded budget stops the turn with exit 7. Checks happen between requests and before accepting tool calls from an over-budget response. A request already in flight may exceed the limit. These are application estimates, not provider billing caps. New workers, retries and explicit resumes have fresh invocation budgets.
