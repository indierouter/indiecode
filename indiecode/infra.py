"""Operator-facing summaries from existing infrastructure clients."""
import argparse
from collections import Counter
import ipaddress
import json
import math
import os
from pathlib import Path
import re

from . import policy
from .ops_probe import (
    MAX_OUTPUT,
    ProbeError,
    check,
    json_lines,
    json_probe,
    probe_options,
    report_checks,
    run_probe,
)
from .state import STATE
from .tools.file_ops import _open_regular

_NAMES = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:@/-]{0,254}")
_NAMESPACE = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){1,19}")
_GITHUB_FIELDS = ("databaseId", "workflowName", "headBranch", "headSha", "status", "conclusion",
                  "event", "createdAt", "updatedAt", "url")
_GITLAB_FIELDS = ("id", "name", "ref", "sha", "status", "source", "created_at", "updated_at", "web_url")
_SSH_COMMAND = (
    "set -e; export LC_ALL=C; uname -sr; "
    "cat /proc/loadavg /proc/uptime; "
    "awk '/^(MemTotal|MemAvailable|SwapTotal|SwapFree):/ {print}' /proc/meminfo"
)


def _target(value):
    if not _NAMES.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a named target or context")
    return value


def _namespace(value):
    if not _NAMESPACE.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a Kubernetes namespace")
    return value


def _repo(value):
    if len(value) > 512 or not _REPOSITORY.fullmatch(value) or any(
        part.startswith("-") or part in (".", "..") for part in value.split("/")
    ):
        raise argparse.ArgumentTypeError("expected [host/]owner/repository or group/project")
    return value


def _object(value):
    if not isinstance(value, dict):
        raise ProbeError("expected a JSON object")
    return value


def _records(value):
    if not isinstance(value, list):
        raise ProbeError("expected a JSON array")
    return [_object(row) for row in value]


def _only(row, fields):
    return {key: row[key] for key in fields if key in row}


def _page(records, limit):
    return {"count": len(records), "shown": min(limit, len(records)), "items": records[:limit]}


def _kube(args):
    return ["kubectl", "--context", args.context, "--namespace", args.namespace,
            "--request-timeout=" + str(args.timeout) + "s"]


def _container_status(item):
    entry = dict(
        _only(item, ("name", "ready", "restartCount")),
        state={kind: _only(_object(state or {}), ("reason", "exitCode"))
               for kind, state in _object(item.get("state") or {}).items()
               if kind in ("running", "waiting", "terminated")},
    )
    last_state = {kind: _only(_object(state or {}), ("reason", "exitCode"))
                  for kind, state in _object(item.get("lastState") or {}).items()
                  if kind in ("running", "waiting", "terminated")}
    if last_state:
        entry["lastState"] = last_state
    return entry


def _pod(row):
    status = _object(row.get("status") or {})
    containers = _records(status.get("containerStatuses") or [])
    init_containers = _records(status.get("initContainerStatuses") or [])
    result = dict(
        _only(status, ("phase", "reason", "startTime")),
        containers=[_container_status(item) for item in containers],
    )
    if init_containers:
        result["initContainers"] = [_container_status(item) for item in init_containers]
    return result


def _deploy(row):
    return _only(_object(row.get("status") or {}), ("replicas", "readyReplicas", "availableReplicas",
                                                    "updatedReplicas", "unavailableReplicas"))


def _event(row):
    event = _only(row, ("type", "reason", "message", "count", "eventTime", "firstTimestamp", "lastTimestamp"))
    event["object"] = _only(_object(row.get("involvedObject") or {}), ("kind", "name", "namespace"))
    return event


def _kubernetes(args):
    kinds = {"pods": _pod, "deployments": _deploy, "events": _event}
    data = _object(json_probe([*_kube(args), "get", args.resource, "--output=json"], args.timeout))
    rows = []
    for row in _records(data.get("items") or []):
        metadata = _only(_object(row.get("metadata") or {}), ("name", "namespace", "creationTimestamp"))
        rows.append({**metadata, **kinds[args.resource](row)})
    return _page(rows, args.limit)


def _metrics(args):
    api = "/apis/metrics.k8s.io/"
    suffix = "/namespaces/" + args.namespace + "/pods"
    try:
        result = json_probe([*_kube(args), "get", "--raw=" + api + "v1" + suffix], args.timeout)
    except ProbeError as exc:
        if exc.status != "error" or "notfound" not in str(exc).lower().replace(" ", ""):
            raise
        result = json_probe([*_kube(args), "get", "--raw=" + api + "v1beta1" + suffix], args.timeout)
    rows = []
    for row in _records(_object(result).get("items") or []):
        metadata = _only(_object(row.get("metadata") or {}), ("name", "namespace"))
        containers = [{**_only(item, ("name",)),
                       "usage": _only(_object(item.get("usage") or {}), ("cpu", "memory"))}
                      for item in _records(row.get("containers") or [])]
        rows.append(dict(metadata, **_only(row, ("timestamp", "window")), containers=containers))
    return _page(rows, args.limit)


def _containers(args):
    docker = args.command == "docker"
    program = ["docker", "--context", args.context] if docker else ["podman"]
    if not docker:
        program += ["--remote=false"] if args.connection == "local" else ["--connection", args.connection]
    if args.metrics:
        program += ["stats", "--no-stream", "--format", "{{json .}}" if docker else "json"]
        fields = ("ID", "Container", "Name", "CPUPerc", "MemUsage", "MemPerc", "NetIO",
                  "BlockIO", "PIDs", "CID", "CPU", "MemUsageBytes", "Mem", "PIDS",
                  "id", "name", "cpu_time", "cpu_percent", "avg_cpu", "mem_usage",
                  "mem_percent", "net_io", "block_io", "pids")
    else:
        program += ["ps", "--all", "--format", "{{json .}}" if docker else "json"]
        fields = ("ID", "Id", "Names", "Image", "State", "Status", "Ports")
    if docker:
        stdout, _ = run_probe(program, args.timeout)
        rows = json_lines(stdout, "docker")
    else:
        rows = _records(json_probe(program, args.timeout) or [])
    return _page([_only(row, fields) for row in rows], args.limit)


def _file_json(path, limit=MAX_OUTPUT, *, private=False):
    stream, info = _open_regular(path)
    with stream:
        if private and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise ProbeError(f"{path} must be owned by the current user with mode 0600",
                             "denied")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ProbeError(f"{path} exceeds the {limit} byte input limit")
    try:
        return _object(json.loads(raw))
    except (ValueError, RecursionError) as exc:
        raise ProbeError(f"{path} does not contain valid JSON") from exc


def _plan(args):
    plan = _file_json(args.file, limit=16 * MAX_OUTPUT)
    version = plan.get("format_version")
    if not isinstance(version, str) or version.split(".", 1)[0] != "1":
        raise ProbeError("expected a saved Terraform or OpenTofu JSON plan with format version 1")
    if not any(key in plan for key in ("planned_values", "resource_changes", "output_changes")):
        raise ProbeError("the JSON file does not contain a Terraform or OpenTofu plan")
    counts = Counter()
    changes = []
    destructive = []
    for row in _records(plan.get("resource_changes") or []):
        address = row.get("address")
        change_obj = _object(row.get("change"))
        actions = change_obj.get("actions")
        if not isinstance(address, str) or not isinstance(actions, list) or not actions or not all(
            isinstance(action, str) for action in actions
        ):
            raise ProbeError("invalid resource change in infrastructure plan")
        if {"create", "delete"}.issubset(actions):
            kind = "replace"
        else:
            kind = "+".join(actions)
        counts[kind] += 1
        if kind == "no-op" and not row.get("previous_address") and not bool(change_obj.get("importing")):
            continue
        change = {**_only(row, ("address", "previous_address", "type", "mode", "action_reason")),
                  "actions": actions}
        if "delete" in actions:
            destructive.append(change)
        else:
            changes.append(change)
    output_actions = []
    for name, value in _object(plan.get("output_changes") or {}).items():
        actions = _object(value).get("actions")
        if isinstance(actions, list) and all(isinstance(action, str) for action in actions):
            if actions != ["no-op"]:
                output_actions.append({"name": name, "actions": actions})
    return {
        **_only(plan, ("format_version", "terraform_version", "timestamp", "applyable",
                       "complete", "errored")),
        "resource_action_counts": dict(sorted(counts.items())),
        "destructive_count": len(destructive),
        "changes": _page(destructive + changes, args.limit),
        "output_changes": _page(output_actions, args.limit),
    }


def _ansible(args):
    inventory = args.inventory.resolve(strict=True)
    if not inventory.is_file() or inventory.suffix.lower() not in (".ini", ".yaml", ".yml", ".json"):
        raise ProbeError("provide a static Ansible inventory in an .ini, .yaml, .yml, or .json file")
    if inventory.stat().st_size > MAX_OUTPUT:
        raise ProbeError(f"inventory exceeds the {MAX_OUTPUT} byte input limit")
    plugins = "ini" if inventory.suffix.lower() == ".ini" else "yaml"
    data = _object(json_probe(["ansible-inventory", "--inventory", str(inventory), "--list"],
                              args.timeout, cwd=Path("/"),
                              env={"ANSIBLE_CONFIG": os.devnull, "ANSIBLE_INVENTORY_ENABLED": plugins,
                                   "ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED": "true",
                                   "ANSIBLE_VAULT_PASSWORD_FILE": None,
                                   "ANSIBLE_VAULT_IDENTITY_LIST": None,
                                   "ANSIBLE_VARS_PLUGINS": None,
                                   "ANSIBLE_INVENTORY_PLUGINS": None}))
    groups = []
    for name, value in sorted(data.items()):
        if name != "_meta":
            values = _only(_object(value), ("hosts", "children"))
            groups.append(dict(name=name, **values))
    return {"groups": _page(groups, args.limit)}


def _helm(args):
    stdout, _ = run_probe(["helm", "list", "--kube-context", args.context,
                           "--namespace", args.namespace, "--deployed", "--failed", "--pending",
                           "--uninstalled", "--superseded", "--uninstalling", "--max", str(args.limit),
                           "--output", "json"], args.timeout)
    try:
        parsed = json.loads(stdout.strip() or "[]")
    except (ValueError, RecursionError) as exc:
        raise ProbeError("helm returned invalid JSON") from exc
    rows = _records(parsed or [])
    return _page([_only(row, ("name", "namespace", "revision", "updated", "status",
                             "chart", "app_version")) for row in rows], args.limit)


def _pipeline(args):
    if args.engine == "github":
        argv = ["gh", "run", "list", "--repo", args.repo, "--limit", str(args.limit),
                "--json", ",".join(_GITHUB_FIELDS)]
        fields = _GITHUB_FIELDS
        env = {"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
    else:
        repo = args.repo
        if "." in repo.split("/", 1)[0] and repo.count("/") >= 2:
            repo = "https://" + repo
        argv = ["glab", "ci", "list", "--repo", repo, "--per-page", str(args.limit), "--output", "json"]
        fields = _GITLAB_FIELDS
        env = {"GLAB_CHECK_UPDATE": "false"}
    rows = _records(json_probe(argv, args.timeout, env=env) or [])
    return _page([_only(row, fields) for row in rows], args.limit)


def _cloud(args):
    env = {}
    if args.engine == "aws":
        argv = ["aws", "--profile", args.profile, "--region", args.region, "--no-cli-pager",
                "--output", "json", "sts", "get-caller-identity"]
        fields = ("Account", "Arn")
    elif args.engine == "azure":
        argv = ["az", "account", "show", "--subscription", args.subscription, "--output", "json",
                "--only-show-errors"]
        fields = ("id", "name", "state", "tenantId", "environmentName")
        env = {"AZURE_EXTENSION_USE_DYNAMIC_INSTALL": "no"}
    else:
        argv = ["gcloud", "projects", "describe", args.project, "--project", args.project,
                "--format=json(projectId,projectNumber,name,lifecycleState,parent)", "--quiet"]
        fields = ("projectId", "projectNumber", "name", "lifecycleState", "parent")
    return _only(_object(json_probe(argv, args.timeout, env=env)), fields)


def _host_profile(name):
    path = STATE.HARNESS_HOME / "ops-hosts.json"
    try:
        profile = _file_json(path, limit=64 * 1024, private=True).get(name)
    except FileNotFoundError:
        profile = None
    if not isinstance(profile, dict) or profile.get("approved") is not True:
        raise ProbeError(f"no approved SSH host profile named {name} in {path}", "denied")
    host, user = profile.get("host"), profile.get("user")
    port = profile.get("port", 22)
    if not isinstance(host, str) or not 1 <= len(host) <= 253:
        raise ProbeError("SSH host must be a hostname or IP address")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host):
        try:
            if ipaddress.ip_address(host).version != 6 or "%" in host:
                raise ValueError("invalid IPv6 address")
        except ValueError as exc:
            raise ProbeError("SSH host must be a hostname or IP address") from exc
    if not isinstance(user, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", user):
        raise ProbeError("invalid SSH profile user")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ProbeError("invalid SSH profile port")
    return host, user, str(port)


def _ssh(args):
    host, user, port = _host_profile(args.profile)
    stdout, _ = run_probe([
        "ssh", "-F", os.devnull, "-T", "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
        "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
        "-o", "ConnectTimeout=" + str(args.timeout), "-l", user, "-p", port,
        "--", host, _SSH_COMMAND,
    ], args.timeout)
    lines = stdout.splitlines()
    if len(lines) < 4 or not lines[0].startswith("Linux ") or not lines[2].split():
        raise ProbeError("SSH response was not the expected Linux health report")
    load = [float(value) for value in lines[1].split()[:3]]
    uptime = float(lines[2].split()[0])
    memory = {}
    for line in lines[3:]:
        key, _, value = line.partition(":")
        if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
            parts = value.split()
            if len(parts) == 2 and parts[1] == "kB":
                memory[key] = int(parts[0]) * 1024
    if len(load) != 3 or "MemTotal" not in memory or not all(math.isfinite(value) for value in (*load, uptime)):
        raise ProbeError("SSH health report was incomplete")
    return {"host": host, "kernel": lines[0], "load_average": load,
            "uptime_seconds": int(uptime), "memory_bytes": memory}


def _parse_monitor_url(url):
    from urllib.parse import unquote, urlsplit
    origin = urlsplit(url)
    try:
        port = origin.port
    except ValueError as exc:
        raise ProbeError("supply an HTTP(S) origin without credentials or query") from exc
    if (origin.scheme not in ("https", "http") or not origin.hostname
            or origin.username is not None or origin.password is not None
            or origin.query or origin.fragment):
        raise ProbeError("supply an HTTP(S) origin without credentials or query")
    raw_path = origin.path or ""
    decoded_path = unquote(raw_path)
    if (any(ord(ch) <= 32 or ord(ch) == 127 for ch in raw_path)
            or any(ord(ch) <= 32 or ord(ch) == 127 for ch in decoded_path)
            or "\\" in raw_path or "\\" in decoded_path
            or any(part in (".", "..") for part in decoded_path.split("/"))):
        raise ProbeError("supply an HTTP(S) origin without credentials, query, or dot path segments")
    if origin.scheme == "http" and origin.hostname not in ("127.0.0.1", "::1"):
        raise ProbeError("use HTTPS for remote monitoring endpoints")
    base_path = raw_path.rstrip("/")
    origin_str = f"{origin.scheme}://{origin.netloc}{base_path}"
    return origin.scheme, origin.hostname, port, base_path, origin_str


def _scrub_token(data, token):
    if len(token) < 3:
        return data
    if isinstance(data, str):
        return data.replace(token, "[redacted]")
    if not isinstance(data, (dict, list)):
        return data
    root = {} if isinstance(data, dict) else []
    stack = [(data, root)]
    while stack:
        src, dst = stack.pop()
        if isinstance(src, dict):
            for key, value in src.items():
                clean_key = key.replace(token, "[redacted]") if isinstance(key, str) else key
                if isinstance(value, str):
                    dst[clean_key] = value.replace(token, "[redacted]")
                elif isinstance(value, dict):
                    child = {}
                    dst[clean_key] = child
                    stack.append((value, child))
                elif isinstance(value, list):
                    child = []
                    dst[clean_key] = child
                    stack.append((value, child))
                else:
                    dst[clean_key] = value
        else:
            for value in src:
                if isinstance(value, str):
                    dst.append(value.replace(token, "[redacted]"))
                elif isinstance(value, dict):
                    child = {}
                    dst.append(child)
                    stack.append((value, child))
                elif isinstance(value, list):
                    child = []
                    dst.append(child)
                    stack.append((value, child))
                else:
                    dst.append(value)
    return root


def _monitor(args):
    # Compute and attach origin on the caller thread before spawning the worker.
    scheme, hostname, port, base_path, origin_str = _parse_monitor_url(args.url)
    args.origin = origin_str
    # Socket timeouts alone do not bound DNS resolution or a slow-response stream.
    import queue
    import threading
    result = queue.SimpleQueue()

    def read():
        try:
            result.put(_monitor_request(args, (scheme, hostname, port, base_path)))
        except Exception as error:
            result.put(error)
    threading.Thread(target=read, daemon=True).start()
    try:
        response = result.get(timeout=args.timeout)
    except queue.Empty:
        raise ProbeError("monitoring request timed out", "timeout") from None
    if isinstance(response, Exception):
        raise response
    return response


def _monitor_request(args, parsed=None):
    """Read an instant Prometheus vector/scalar or Grafana dashboard metadata."""
    import contextlib
    import http.client
    from urllib.parse import urlencode
    if parsed is None:
        scheme, hostname, port, base_path, origin_str = _parse_monitor_url(args.url)
        args.origin = origin_str
    else:
        scheme, hostname, port, base_path = parsed
    if args.command == "prometheus":
        if not args.query.strip() or len(args.query) > 4096:
            raise ProbeError("supply a PromQL expression of up to 4096 characters")
        path = base_path + "/api/v1/query?" + urlencode({"query": args.query, "timeout": str(args.timeout) + "s"})
    else:
        path = base_path + "/api/search?" + urlencode({"type": "dash-db", "limit": args.limit})
    headers = {"Accept": "application/json"}
    token = ""
    if args.token_env:
        token = os.environ.get(args.token_env, "")
        if not token:
            raise ProbeError("monitoring token is unset")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in token):
            raise ProbeError("monitoring token contains invalid header characters")
        headers["Authorization"] = "Bearer " + token
    connection = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    try:
        with contextlib.closing(connection(hostname, port, timeout=args.timeout)) as conn:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            if resp.status != 200:
                raise ProbeError(f"monitoring HTTP {resp.status}")
            raw = resp.read(MAX_OUTPUT + 1)
    except (http.client.HTTPException, OSError, ValueError):
        raise ProbeError("monitoring request failed") from None
    if len(raw) > MAX_OUTPUT:
        raise ProbeError("monitoring response exceeds size limit")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ProbeError("monitoring endpoint returned invalid JSON") from None
    if token:
        data = _scrub_token(data, token)
    if args.command == "grafana":
        return _page([_only(row, ("uid", "title", "folderTitle", "url")) for row in _records(data)], args.limit)
    payload = _object(data)
    body = _object(payload.get("data"))
    result_type = body.get("resultType")
    if payload.get("status") != "success" or result_type not in ("vector", "scalar"):
        raise ProbeError("expected an instant vector or scalar response")
    if result_type == "scalar":
        scalar = body.get("result")
        if not isinstance(scalar, list) or len(scalar) != 2:
            raise ProbeError("expected a scalar [timestamp, value] response")
        return {"resultType": "scalar", "value": scalar}
    return _page([_only(row, ("metric", "value")) for row in _records(body.get("result"))], args.limit)


def cli(argv):
    parser = argparse.ArgumentParser(prog="ic infra", description="Read-only infrastructure reports")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("prometheus", "grafana"):
        sub = commands.add_parser(name)
        sub.add_argument("--url", required=True, help="monitoring server origin")
        sub.add_argument("--token-env", help="name of environment variable holding a bearer token")
        if name == "prometheus":
            sub.add_argument("--query", default="up")
        probe_options(sub, limit=True)
    for name in ("docker", "podman", "kubernetes", "metrics", "helm", "terraform", "tofu",
                 "ansible", "ci", "cloud", "ssh"):
        if name == "ci":
            ci = commands.add_parser(name).add_subparsers(dest="engine", required=True)
            for engine in ("github", "gitlab"):
                sub = ci.add_parser(engine)
                sub.add_argument("--repo", required=True, type=_repo)
                probe_options(sub, limit=True)
            continue
        if name == "cloud":
            cloud = commands.add_parser(name).add_subparsers(dest="engine", required=True)
            for engine, fields in (("aws", ("profile", "region")), ("azure", ("subscription",)),
                                   ("gcp", ("project",))):
                sub = cloud.add_parser(engine)
                for field in fields:
                    sub.add_argument("--" + field, required=True, type=_target)
                probe_options(sub)
            continue
        sub = commands.add_parser(name, aliases=["k8s"] if name == "kubernetes" else (
            ["opentofu"] if name == "tofu" else []))
        probe_options(sub, limit=name != "ssh")
        if name in ("docker", "kubernetes", "metrics", "helm"):
            sub.add_argument("--context", type=_target, required=True)
        if name in ("kubernetes", "metrics", "helm"):
            sub.add_argument("--namespace", type=_namespace, required=True)
        if name == "podman":
            sub.add_argument("--connection", type=_target, required=True,
                             help="an existing Podman connection name or 'local'")
        if name in ("docker", "podman"):
            sub.add_argument("--metrics", action="store_true", help="take a single statistics sample")
        if name == "kubernetes":
            sub.add_argument("--resource", choices=("pods", "deployments", "events"), default="pods")
        if name in ("terraform", "tofu"):
            sub.add_argument("file", type=Path, metavar="PLAN.json")
        if name == "ansible":
            sub.add_argument("--inventory", type=Path, required=True)
        if name == "ssh":
            sub.add_argument("--profile", type=_target, required=True)
    args = parser.parse_args(argv)
    STATE.JSON_MODE = args.json
    policy.require_valid()
    name = {"k8s": "kubernetes", "opentofu": "tofu"}.get(args.command, args.command)
    engine = getattr(args, "engine", None)
    fields, collect = {
        "docker": (("context",), _containers),
        "podman": (("connection",), _containers),
        "kubernetes": (("context", "namespace", "resource"), _kubernetes),
        "metrics": (("context", "namespace"), _metrics),
        "helm": (("context", "namespace"), _helm),
        "terraform": (("file",), _plan),
        "tofu": (("file",), _plan),
        "ansible": (("inventory",), _ansible),
        "ci": (("repo",), _pipeline),
        "cloud": ({"aws": ("profile", "region"), "azure": ("subscription",),
                   "gcp": ("project",)}.get(engine), _cloud),
        "ssh": (("profile",), _ssh),
        "prometheus": ((), _monitor),
        "grafana": ((), _monitor),
    }[name]
    target = {field: str(getattr(args, field)) for field in fields}
    command = "infra " + name + (" " + engine if engine else "")
    checks = [check(engine or name, lambda: collect(args))]
    if hasattr(args, "origin"):
        target["origin"] = args.origin
    code = report_checks(command, checks, args.json, target=target)
    return 3 if checks[0]["status"] == "denied" else code
