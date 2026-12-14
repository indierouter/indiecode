# Headless server

The indiecode server exposes agent runs, sessions, and events over HTTP for trusted operators. A host installation defaults to one Docker worker per run. If Docker or its resource controls are unavailable, startup fails. For trusted workloads with shared filesystem access, explicitly choose `ic --serve --sandbox process` or `INDIECODE_SERVER_SANDBOX=process`. The command-line option takes precedence. The prebuilt service image, Compose and Kubernetes examples explicitly select process mode inside their existing container boundary. They do not mount the Docker socket.

## Local use

Build the worker image from the source checkout on the Docker host. Select a workspace the worker UID can access, then start the server. It binds to loopback by default. Run the client in a second terminal.

```sh
docker build -t indiecode:9.0 .
ic --serve --port 8080
python3 sdk.py --server http://127.0.0.1:8080 --mode plan 'Summarize the tests'
```

The server reads its model provider settings from the usual indiecode configuration. Use `ic --serve --no-extensions` to disable plugins, hooks and MCP in every worker. See [trusted Docker extensions](docker-extensions.md) to provision them. Workers do not automatically commit changes to the current branch. `INDIECODE_API_KEY` authenticates the server to that provider. `INDIECODE_SERVER_API_KEY` authenticates the SDK CLI to indiecode and can also be passed with `--api-key`.

## Authenticated deployment

Configure a key file for non-loopback binds. Every `/v1/` endpoint then requires `Authorization: Bearer <key>`. Put a TLS proxy or a private network in front of a remote deployment to protect the keys and run content in transit.

Set `INDIECODE_SERVER_API_KEY_FILE` or pass `--api-key-file` with a readable file containing one bearer key per line. Leading and trailing whitespace, blank lines, and comment lines beginning with `#` are ignored. Each key in this format has full access to the configured server workspace. Startup fails if the configured file is unreadable or contains no keys.

| Setting | Default | Behavior |
| --- | --- | --- |
| `INDIECODE_WORKSPACE_ROOT` | indiecode's startup working directory | An existing directory. Omitted `cwd` uses this root. Relative `cwd` values resolve from the root and absolute values must resolve within it. |
| `INDIECODE_MAX_CONCURRENT` | `4` | Active workers, from 1 to 32. The server holds up to 32 pending runs and returns HTTP 429 once the queue is full. |
| `INDIECODE_SERVER_DRAIN_TIMEOUT` | `15` | Seconds to let active runs finish after SIGTERM or SIGINT. The server stops admitting runs, cancels pending work, and terminates remaining workers after the grace period. |
| `INDIECODE_SERVER_CALLBACK_HOSTS` | empty | Comma-separated hostnames allowed in completion callback URLs. Clients can supply an `on_complete` URL and an optional HMAC signing `secret`. |

The unauthenticated `GET /livez` probe checks that the HTTP process responds. `GET /readyz` returns HTTP 503 during shutdown drain. `GET /v1/health` includes the server version and follows the API authentication policy.

`GET /v1/metrics` exposes Prometheus gauges for active runs and queue depth and a counter for completed runs by outcome since startup.

### Scoped keys

Set `INDIECODE_SERVER_ACCESS_FILE` to a JSON policy file outside the workspace. Use this setting with the Docker server. Each entry identifies a key holder, their role, and a workspace directory relative to `INDIECODE_WORKSPACE_ROOT`. Place projects in sibling directories to assign distinct workspace scopes. Multiple keys can share a project while keeping separate run and session histories.

```json
{
  "keys": [
    {
      "id": "review-bot",
      "sha256": "REPLACE_WITH_THE_64_HEX_DIGIT_SHA256_OF_THE_BEARER_KEY",
      "role": "plan",
      "workspace": "inventory"
    }
  ]
}
```

Generate a random bearer key for each entry and store its SHA-256 digest in the policy. Pass the original key in the client authorization header or through the SDK's `INDIECODE_SERVER_API_KEY` environment variable. Keep the same `id` and workspace when rotating the key to preserve session access.

- `plan` starts read-only runs and can inspect, steer, cancel, or resume its own work.
- `run` starts `edit` or `plan` runs and may also rewind its own checkpoints.

Relative `cwd` paths resolve within the key's assigned directory. The worker mounts that directory, uses the offline model relay, and has a separate session namespace. Scoped requests have no access to other keys' runs, events, patches, or sessions. They have no access to server-wide metrics, extension hooks, custom environment, supplied secrets, callbacks, or `yolo` mode. Use a newline-delimited key file for a deployment that needs this trusted-operator access. Configure one key-file format per server.

The scoped server writes access records to `server-audit.jsonl` under the server's indiecode home. Set `INDIECODE_SERVER_AUDIT_LOG` to choose another private file outside the workspace or enable the same logging for a legacy deployment. Each record contains the time, principal ID when authenticated, HTTP method, route template, and response status. Credentials, prompts, request bodies, and query parameters are excluded.

### Docker workers on a Linux host

Build the worker image and start the server on the Linux Docker host. This mode requires a local Docker Engine at `/var/run/docker.sock`, access to that socket for the server account, and Docker support for CPU, memory, swap, PID limits, and seccomp. The server checks the Engine and image during startup. If Docker setup or worker creation fails, the server exits or the run fails. Every run on a Docker-configured server uses this worker mode.

```sh
docker build -t indiecode:9.0 .
INDIECODE_SERVER_SANDBOX=docker \
INDIECODE_WORKSPACE_ROOT=/srv/indiecode/work \
INDIECODE_SERVER_SANDBOX_NETWORK=bridge \
INDIECODE_BASE_URL=https://model.example/v1 \
ic --serve --port 8080
```

Set the provider key and model using the usual configuration. Docker mode accepts literal keys or environment variables. Configure credential managers to export keys to the server environment before startup. Docker mode does not invoke `api_key_command`.

**Default networking** uses `none`. The container has no general network route. A per-run Unix socket connects it to a model relay on the server. The relay forwards model discovery and inference for the selected model to the configured HTTP(S) base URL, including localhost endpoints. It constructs the upstream authentication headers on the host and rejects redirects. Use provider URLs without embedded credentials or query strings. Code in the container can use the socket to make billable requests for that model during the run. Run-specific `env` and `secrets` supplied by the caller are still visible inside the worker.

**Bridge networking** is an explicit alternative for tools that need network access. The example above uses `bridge`. The worker receives the selected provider key and connects to the provider directly. Use an address reachable from the bridge. Here `localhost` refers to the worker. A bridge may allow access to the host, other services and the internet. Apply network and firewall rules accordingly.

| Setting | Default | Behavior |
| --- | --- | --- |
| `INDIECODE_SERVER_SANDBOX` | `docker` on hosts | Set `process` to share the server OS account and filesystem. |
| `INDIECODE_SERVER_SANDBOX_EXTENSIONS_DIR` | unset | Absolute path to a dedicated, reviewed extension directory outside the workspace. Restart after changes. |
| `INDIECODE_SERVER_SANDBOX_IMAGE` | `indiecode:9.0` | A trusted, locally built worker image. The server resolves its image ID at startup and disables automatic pulls. |
| `INDIECODE_SERVER_SANDBOX_NETWORK` | `none` | `none` disables external worker networking. An existing Docker bridge name explicitly enables it. |
| `INDIECODE_SERVER_SANDBOX_MEMORY_MIB` | `512` | Memory cap from 64 to 65536 MiB. The container has no additional swap allowance. |
| `INDIECODE_SERVER_SANDBOX_CPU_MILLICORES` | `1000` | CPU quota from 100 to 32000 millicores. 1000 is one core. |
| `INDIECODE_SERVER_SANDBOX_PIDS` | `128` | Process and thread limit from 16 to 4096. |
| `INDIECODE_SERVER_SANDBOX_STATE_DIR` | `docker-sandbox` under indiecode home | Private server-owned state directory for Docker sessions and their temporary staging files. Keep it outside the workspace. |

The worker runs as the server account's numeric UID and GID. A root server uses UID and GID 1000 for its workers. Grant that identity the required workspace access. Docker mounts the configured workspace at `/work`, read-only in `plan` mode and writable in `edit` and `yolo` modes. The image filesystem is read-only. Workers get temporary storage, a fresh home, and any session they resume. They receive the run's `env` and `secrets` and the selected provider settings. The server's indiecode home, API key file, Docker socket, extra host mounts, and host environment stay outside the container. Keep any sensitive files or service sockets outside the workspace itself. The mounted workspace is shared with other trusted operators and remains writable in edit modes. Apply host quotas separately if you need a workspace disk limit.

**Git and recovery.** Edit and yolo runs in a writable Git repository create checkpoints by default. Grant the worker ownership and write access to the repository and its Git metadata. Linked worktrees whose Git data is outside the mount need a self-contained checkout. Plan runs skip snapshots. Use `ic --serve --no-checkpoint` to disable Docker checkpoints and server rewind. The diff and rewind endpoints run Git inside short-lived offline containers with the same resource limits and no provider relay, session directory, extensions or credentials. A rewind changes the shared working tree, preserves later files and leaves the Git index and branch intact. Stop concurrent edits before rewinding. The API restores files only. Session listing and resume use Docker session storage.

**Extensions.** Docker workers load only the [operator-provisioned snapshot](docker-extensions.md). Project code, host plugins and workspace trust records are not imported automatically. Review the files, set `INDIECODE_SERVER_SANDBOX_EXTENSIONS_DIR` and restart the server. Each run gets a separate copy in the worker's temporary state directory.

Pass `--sandbox docker` to the SDK CLI or `sandbox={"mode": "docker"}` to `Client.run` or `Client.resume` to require Docker. A process-mode server returns HTTP 409 for that assertion. Run and health responses include the selected `sandbox` mode.

### Docker Compose

For first-time setup, create `.indiecode-server-keys` with a generated key and ensure the container's UID 1000 can read it. The Compose example serves on host loopback and mounts `./work` at `/work` and a named volume for indiecode state. Put the project under `./work` and grant UID 1000 the required access. Set model provider options in the environment if your provider differs from the example.

```sh
(
  set -eC
  mkdir -p work
  umask 077
  INDIECODE_SERVER_API_KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
  export INDIECODE_SERVER_API_KEY
  printf '%s\n' "$INDIECODE_SERVER_API_KEY" > .indiecode-server-keys
  # If your host UID differs from container UID 1000, make the key file readable by UID/GID 1000
  # (for example: sudo chown 1000:1000 .indiecode-server-keys, or chgrp 1000 .indiecode-server-keys && chmod 640 .indiecode-server-keys).
  docker compose up --build -d --wait
  python3 sdk.py --server http://127.0.0.1:8080 --mode plan --cwd . 'Summarize this workspace'
)
```

### Kubernetes

Build and publish the image for your cluster, then set its reference in `k8s/deployment.yaml` and `k8s/job.yaml`. Create the `indiecode-secrets` Secret with `server-keys` containing the newline-delimited server key file, `client-key` containing a matching bearer key without a trailing newline, and `api-key` containing the model provider credential. Set the provider URL and model in the Deployment's ConfigMap. Apply `k8s/deployment.yaml`, then provision the repository at `/work/repo` on the workspace PVC and apply `k8s/job.yaml`. The Job uses the internal Service and reads its client key from the Secret. Failed and aborted runs cause the Job's CLI process to exit nonzero.

## Runs and events

Create a run with `POST /v1/runs`. The request takes `prompt` and optional `cwd`, `model`, `mode`, `effort`, `codemode`, `timeout`, `max_rounds`, `env`, `secrets`, `callbacks`, `session_id`, and `sandbox`. Automatic `@file` attachments use relative paths inside the run's working directory. The server supports modes `plan`, `edit`, and `yolo`. `timeout` is a worker timeout in seconds. Set `sandbox` to `{"mode":"docker"}` to require a Docker worker. Operators configure resource limits on the server.

- Read the run with `GET /v1/runs/{id}` or read its output with `GET /v1/runs/{id}/result`. Terminal statuses are `done`, `failed`, and `aborted`. The server keeps the latest 64 completed runs in memory.
- Read the checkpoint-based patch with `GET /v1/runs/{id}/diff`. The patch is captured after the worker ends when a turn checkpoint exists. The response can include an `error` alongside a partial patch if output exceeds the size limit.
- Send steering with `POST /v1/runs/{id}/steer` and a `message`, or cancel with `POST /v1/runs/{id}/abort`.
- List persisted sessions with `GET /v1/sessions`. Use `POST /v1/sessions/{id}/resume` with a new prompt to resume one. A completed run with checkpoints can rewind through `POST /v1/runs/{id}/rewind` using `latest`, a one-based checkpoint number, or a checkpoint ref belonging to that session.
- Stream events with `GET /v1/runs/{id}/events`. Send `Last-Event-ID` to resume after the last processed ID. The server retains up to 500 events per run and caps the retained payload at 512 KiB. An `event_gap` indicates that some events aged out. `run_finished` ends the stream.

The Python SDK can wait for completion or expose the event stream.

```python
import os

from indiecode.sdk import Client

with Client("http://127.0.0.1:8080", api_key=os.environ.get("INDIECODE_SERVER_API_KEY")) as client:
    run = client.run("Review the tests", cwd="repo", mode="plan", wait=False)
    for event in run.stream_events():
        print(event)
    result = run.wait()
    print(result.status, result.error or result.text)
```

The SDK reconnects interrupted event streams from the last complete event. Pass `last_event_id` to `run.stream_events()` to start at a known cursor. Use `sdk.py --no-wait` to submit a run and get its ID without waiting for completion.
