# Automation and operator changes

## Required project checks

Create `.indiecode/config.json` in the workspace.

```json
{
  "verify_cmd": "python3 tests/run_all.py",
  "verify_timeout": 300
}
```

Review the command, any scripts it invokes and all project extensions before granting trust. Run `/trust` for a persistent grant or use `--trust` for a single invocation. The timeout accepts integer seconds from 1 to 3600 and defaults to 300. The harness captures the command before starting a turn and checks shell permissions before running it.

A successful edit or yolo turn runs the check once, including a turn that made no file changes. The check applies to the TUI, readline, one-shot requests, RPC and ordinary server workers. A failed command or timeout emits a failed verification and prevents the final success event. The CLI exits with 4. The assistant's streamed text can arrive before verification, so use the terminal event to decide whether the turn passed.

- An explicit `--verify COMMAND` replaces the configured check for one turn. Its timeout comes from `--verify-timeout`.
- Plan mode, review, untrusted projects and `--no-extensions` skip automatic verification. Changes to project config invalidate persistent trust. Review the new file before granting it again.
- For a mandatory CI check, supply a known command explicitly. Project configuration and test scripts are part of the working tree. Run untrusted jobs in isolated environments.
- `ic verify --command 'python3 tests/run_all.py'` checks the workspace without a model turn.

## Interactive operator changes

`ic change` helps a Linux administrator preview and approve a change with an explicit recovery command. It runs locally without a model or project extensions. It is a CLI command only. Use a disposable directory to try the workflow.

```sh
workspace=$(mktemp -d)
ic change --cwd "$workspace" \
  --apply 'printf "enabled\n" > feature' \
  --check 'grep -qx enabled feature' \
  --rollback 'mv feature feature.failed'
```

The default is a preview. Add `--json` for a machine-readable plan. To run the example, repeat it with `--execute` and type the approval phrase shown on the terminal. Check the working directory, effective UID, timeout and all three commands. The phrase includes a digest of those inputs. Execution requires a terminal even in yolo mode. A deny rule or plan mode blocks the operation. Keep credentials out of command arguments and the preview.

Each step runs in a new shell with the current user's privileges and a per-step `--timeout` of 300 seconds by default. Shell stdin is closed. The harness never prompts for a privilege password. If a command requires an existing privilege grant, specify it explicitly in the command, for example with `sudo -n`. Review the recovery command with the same care as the change.

If apply fails, the check is skipped. A failed, timed-out or interrupted apply or check triggers the approved rollback once. Make rollback safe after partial execution and preserve any required backups before changing state. A successful check skips rollback. Exit 4 indicates an unsuccessful change with a successful rollback command, 5 indicates a failed rollback, and 130 indicates interruption with successful rollback. A zero rollback exit status only confirms the command succeeded. Verify that the system returned to the desired state. Power loss, forced termination and external changes can require manual recovery.

The private receipt in `$INDIECODE_HOME/changes/` contains a plan digest, workspace, UID, timestamps and step outcomes. It omits command strings and output. A receipt left in `running` requires investigation before retrying.

## Bidirectional JSONL

Run `ic --rpc --no-extensions` for a persistent session over stdin and stdout. Use `--resume ID` to continue an existing one. Use `--plan` to limit available tools. The mode uses the usual provider and permission settings and declines interactive confirmations. Send one UTF-8 JSON object per line, up to 1 MiB including the newline. Prompt and steering text are literal, with no automatic file attachments.

Read until the `ready` event, which includes protocol version 1 and a session ID. Startup diagnostics may precede it. Send the following example one line at a time, waiting for the first turn to finish before closing.

```jsonl
{"id":1,"method":"prompt","text":"Explain the test suite"}
{"id":2,"method":"status"}
{"id":3,"method":"close"}
```

Use a distinct string or integer ID for each request. There is one active prompt per connection. A prompt receives `started`, zero or more `event` packets and one of `done`, `error` or `aborted`. Each event wraps an ordinary JSONL event under the `event` key. Examples include `content_delta`, `tool_call`, `tool_result`, `usage` and `verification`. A final `done` includes the full result. Check the terminal response for each prompt even if the process exits successfully.

While prompt 1 runs, these commands can steer it at the next tool round or cancel it.

```jsonl
{"id":4,"method":"steer","target":1,"text":"Focus on the server tests"}
{"id":5,"method":"abort","target":1}
```

The control request gets an `ack` if accepted. Steering is queued up to 16 messages and expires at turn end. An additional prompt or a close request during a turn returns `busy`. A stale target returns an error. `status` reports the session ID and active prompt ID. Closing stdin waits for the current turn, releases the session and exits. Use `abort` before closing to cancel outstanding work.
