# Linux operations and infrastructure

`ic ops` and `ic infra` run directly from the operator CLI. They use fixed read-only probes, require no model provider, and run with the invoking user's permissions.

## Local Linux diagnostics

| Command | Report |
| --- | --- |
| `ic ops health` | Host information, load, CPU ticks, memory and swap, pressure stall counters, filesystem usage, disk I/O and failed systemd services |
| `ic ops diagnose` | Health, block devices, interfaces, routes, listeners, cached package updates and kernel settings |
| `ic ops service nginx` | State, result, restart count and systemd resource accounting for a single service |
| `ic ops logs nginx --since "1 hour ago" --lines 100` | Recent journal entries for a single service |
| `ic ops network` | Local interfaces, IPv4 and IPv6 routes, and TCP and UDP listeners |
| `ic ops storage --cwd /path/to/workspace` | Bytes and inodes for the selected filesystem, block devices and disk I/O |
| `ic ops updates` | Package versions available from local APT, DNF, Yum or Pacman metadata |
| `ic ops audit` | SELinux and AppArmor visibility, the process security label, and selected kernel settings |

Systemd commands use the system manager and journal access granted to the current user. Journal timestamps use systemd time syntax. [systemctl reference](https://www.freedesktop.org/software/systemd/man/latest/systemctl.html) · [journalctl reference](https://www.freedesktop.org/software/systemd/man/latest/journalctl.html)

External commands default to 10 seconds each. Use `--timeout SECONDS` after the subcommand for a value between 1 and 60 seconds. Individual reports distinguish successful collection, missing tools, errors and timeouts. Multi-probe reports succeed when any probe supplies data. Inspect each check's status for missing data. A successful report can include failed services or other conditions to investigate.

Append `--json` for one object with `command`, `target`, `ok` and `checks`. Every check contains `name`, `status` and either `data` or `detail`.

## Infrastructure diagnostics

Use installed, authenticated CLI clients and supply a target on each invocation. List commands accept `--limit 1..100` to cap records shown. Client wrappers require a POSIX host and cap combined standard output and standard error at 2 MiB per invocation.

```sh
ic infra docker --context staging
ic infra podman --connection local --metrics
ic infra kubernetes --context staging --namespace app --resource deployments
ic infra kubernetes --context staging --namespace app --resource events
ic infra metrics --context staging --namespace app
ic infra helm --context staging --namespace app
ic infra ci github --repo team/app --limit 10
ic infra ci gitlab --repo gitlab.example.com/team/app --limit 10
ic infra cloud aws --profile staging --region us-west-1
ic infra cloud azure --subscription staging
ic infra cloud gcp --project staging-app
```

- Docker and Podman report container state and expose a single resource-usage sample with `--metrics`. A Podman target can be an existing connection name or `local`. [Docker container listing](https://docs.docker.com/reference/cli/docker/container/ls/) · [Podman container statistics](https://docs.podman.io/en/latest/markdown/podman-stats.1.html)
- Kubernetes reports pods by default. Deployment and event summaries are also available. The metrics command reads namespace pod CPU and memory values from the Kubernetes Metrics API. Helm lists releases in the chosen namespace. [kubectl reference](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_get/) · [Metrics API](https://kubernetes.io/blog/2026/08/27/kubernetes-v1-37-metrics-api-ga/) · [Helm list](https://helm.sh/docs/helm/helm_list/)
- GitHub and GitLab report recent pipeline state metadata. Cloud commands report the AWS caller identity, Azure subscription or Google Cloud project. [GitHub CLI](https://cli.github.com/manual/gh_run_list) · [GitLab CLI](https://docs.gitlab.com/cli/ci/list/) · [AWS CLI](https://docs.aws.amazon.com/cli/latest/reference/sts/get-caller-identity.html) · [Azure CLI](https://learn.microsoft.com/en-us/cli/azure/account?view=azure-cli-latest#az-account-show) · [Google Cloud CLI](https://docs.cloud.google.com/sdk/gcloud/reference/projects/describe)

### Offline plan and inventory review

Use `ic infra terraform PLAN.json` or `ic infra tofu PLAN.json` with an existing JSON plan export from `terraform show -json` or `tofu show -json`. The report includes resource action counts, prioritizes deletes and replacements, and omits plan values. JSON plan exports themselves can contain sensitive values. [Terraform plan format](https://developer.hashicorp.com/terraform/internals/json-format) · [OpenTofu plan format](https://opentofu.org/docs/internals/json-format/)

Use `ic infra ansible --inventory inventory.ini` to review groups, child groups and hosts. The command uses `ansible-inventory` with the built-in static INI or YAML parser. It accepts `.ini`, `.yml`, `.yaml` and `.json` inventory files and omits variables from the report. [Ansible inventory reference](https://docs.ansible.com/projects/ansible/latest/cli/ansible-inventory.html)

### SSH host health

Add named profiles to `$INDIECODE_HOME/ops-hosts.json` or `~/.indiecode/ops-hosts.json`. Set permissions to `0600` and approve the specific profiles you intend to use.

```json
{
  "staging": {
    "host": "staging.example.com",
    "user": "operator",
    "port": 22,
    "approved": true
  }
}
```

`ic infra ssh --profile staging` runs a fixed command that reads the remote Linux kernel version, load, uptime and memory. It uses OpenSSH batch mode, default key authentication and strict known-host verification. The named host must already be present in the applicable known-hosts file. [OpenSSH client configuration](https://man.openbsd.org/ssh_config)

## Reversible workspace file changes

```sh
ic change file service.conf --from service.proposed.conf
ic change file service.conf --from service.proposed.conf --execute
ic change restore RECEIPT_ID
ic change restore RECEIPT_ID --execute
```

The file workflow targets one existing UTF-8 file of up to 256 KiB. Both paths are relative to the workspace by default. Use `--cwd` to select another workspace. The target must be inside that workspace. Preview displays the before and after digests and a unified diff. Use `--json` for a machine-readable preview.

Execution requires a terminal and approval of the displayed digest. IndieCode checks the file again, records a private backup and a receipt in `$INDIECODE_HOME/changes`, replaces the file atomically, and verifies its contents, mode and ownership. If verification fails, IndieCode attempts to restore and verify the original. A receipt can also be used for an approved restore later. Restore checks the backup integrity and rejects a stale receipt when the live file differs from both the original and approved replacement.

### Validating and reloading a configuration

Add `--validate COMMAND` to validate the on-disk replacement, `--reload COMMAND` to activate it and `--check COMMAND` to check the result. Commands use separate shells, the selected workspace, normal shell policy and a per-step timeout of 60 seconds by default. The approval digest covers the commands too. Validation and a final check are required with reload or `--system`. On failure the transaction attempts to restore the previous file. If reload was attempted, it runs reload and check on the restored file too. Exit 5 means rollback failed and requires operator attention.

`--system` selects an existing file under `/etc` instead of the workspace. Supply it explicitly on restore as well. Use a trusted workspace, proposal, configuration and commands. The harness runs with your current OS permissions and never elevates automatically. Review the diff and commands before adding `--execute`. A crash can interrupt restoration. Check the receipt and service state before continuing.

```sh
ic change file /etc/nginx/nginx.conf --system --from ./nginx.proposed.conf \
  --validate 'nginx -t' --reload 'systemctl reload nginx' --check 'systemctl is-active nginx'
```

### Monitoring

`ic infra prometheus --url https://metrics.example.org --query up` returns an instant vector.
`ic infra grafana --url https://grafana.example.org --token-env GRAFANA_TOKEN` lists dashboard metadata.
Both accept `--token-env NAME`, `--timeout`, `--limit` and `--json`. Use an HTTPS origin or a numeric local loopback HTTP origin. The clients never follow redirects. Treat returned labels as potentially sensitive.

File validation runs against the replaced file before any explicit reload. A service that watches files can observe a change immediately. Validate the proposal separately first for those services. Make `--check` a health test valid for both configurations. The restore preview reuses the recorded commands and timeout unless you override them, and checks current policy again. Approving a restore with commands reruns the service steps even if the backup already matches the file on disk.
