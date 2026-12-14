"""Fixed, read-only Linux health and diagnostic reports."""
import argparse
import os
import platform
import re
import shutil
from pathlib import Path

from . import operations, policy
from .ops_probe import (
    ProbeError,
    bounded_int,
    check,
    json_lines,
    json_probe,
    probe_options,
    report_checks,
    run_probe,
)
from .state import STATE

_SERVICE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:@-]{0,199}")
_SERVICE_FIELDS = (
    "Id", "LoadState", "ActiveState", "SubState", "Result", "UnitFileState",
    "MainPID", "NRestarts", "ExecMainStatus", "CPUUsageNSec", "MemoryCurrent",
    "TasksCurrent", "IOReadBytes", "IOWriteBytes", "FragmentPath",
)
_JOURNAL_FIELDS = ("__REALTIME_TIMESTAMP", "PRIORITY", "_SYSTEMD_UNIT",
                   "SYSLOG_IDENTIFIER", "MESSAGE")


def _unit(value):
    if not _SERVICE.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a single systemd service name")
    if value.endswith(".service"):
        return value
    if value.endswith((".socket", ".target", ".timer", ".scope", ".mount", ".slice", ".path")):
        raise argparse.ArgumentTypeError("expected a .service unit")
    return value + ".service"


def _since(value):
    if not value.strip() or len(value) > 128 or not value.isprintable():
        raise argparse.ArgumentTypeError("expected a systemd time expression up to 128 characters")
    return value


def _read(path):
    with Path(path).open(encoding="utf-8", errors="replace") as stream:
        data = stream.read(256 * 1024 + 1)
    if len(data) > 256 * 1024:
        raise ProbeError(f"{path} exceeds the diagnostic input limit")
    return data


def _cpu():
    with Path("/proc/stat").open(encoding="ascii") as stream:
        aggregate = stream.readline().split()
    labels = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal",
              "guest", "guest_nice")
    if len(aggregate) < 5 or aggregate[0] != "cpu":
        raise ProbeError("/proc/stat is missing aggregate CPU counters")
    return {
        "load_average": list(os.getloadavg()),
        "online_cpus": os.cpu_count(),
        "available_cpus": len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count(),
        "ticks_per_second": os.sysconf("SC_CLK_TCK"),
        "ticks": dict(zip(labels, map(int, aggregate[1:]))),
    }


def _pressure():
    data = {}
    missing = []
    for resource in ("cpu", "memory", "io"):
        try:
            text = _read("/proc/pressure/" + resource)
        except (FileNotFoundError, PermissionError, OSError):
            missing.append(resource)
            continue
        values = {}
        for line in text.splitlines():
            if not line.strip():
                continue
            kind, *fields = line.split()
            values[kind] = {
                name: int(value) if name == "total" else float(value)
                for name, value in (part.split("=", 1) for part in fields)
            }
        data[resource] = values
    if not data:
        raise ProbeError("Linux pressure stall information is unavailable", "unavailable")
    return {"resources": data, "unavailable": missing}


def _disk_io():
    rows = []
    keys = ("reads_completed", "reads_merged", "sectors_read", "reading_ms",
            "writes_completed", "writes_merged", "sectors_written", "writing_ms",
            "in_flight", "io_ms", "weighted_io_ms")
    for line in _read("/proc/diskstats").splitlines():
        fields = line.split()
        if len(fields) < 14:
            continue
        if fields[2].startswith(("loop", "ram")):
            continue
        rows.append({"device": fields[2], **dict(zip(keys, map(int, fields[3:14])))})
    return {"device_count": len(rows), "devices": rows[:100]}


def _failed_services(timeout):
    stdout, _ = run_probe(["systemctl", "list-units", "--failed", "--type=service",
                           "--no-legend", "--plain", "--no-pager"], timeout)
    rows = []
    for line in stdout.splitlines():
        fields = line.split(None, 4)
        if len(fields) >= 4:
            rows.append(dict(zip(("unit", "load", "active", "substate", "description"), fields)))
    return {"failed_count": len(rows), "failed": rows[:100]}


def _service(unit, timeout):
    stdout, _ = run_probe(["systemctl", "show", "--all", "--no-pager",
                           "--property=" + ",".join(_SERVICE_FIELDS), "--", unit], timeout)
    fields = {key: value for key, _, value in (line.partition("=") for line in stdout.splitlines())
              if key in _SERVICE_FIELDS}
    if not fields or fields.get("LoadState") == "not-found":
        raise ProbeError(f"service not found: {unit}")
    for key, value in fields.items():
        if value.isdecimal():
            fields[key] = None if value == "18446744073709551615" else int(value)
        elif value == "[not set]":
            fields[key] = None
    return fields


def _logs(unit, since, lines, timeout):
    stdout, _ = run_probe(["journalctl", "--no-pager", "--quiet", "--output=json",
                           "--output-fields=" + ",".join(_JOURNAL_FIELDS),
                           "--lines=" + str(lines), "--since=" + since,
                           "--unit=" + unit], timeout)
    entries = json_lines(stdout, "journalctl")
    return {"unit": unit, "since": since, "entries": [
        {key: row[key] for key in _JOURNAL_FIELDS if key in row} for row in entries[:lines]
    ]}


def _listeners(timeout):
    stdout, _ = run_probe(["ss", "-H", "-lntu"], timeout)
    rows = []
    for line in stdout.splitlines():
        fields = line.split()
        if len(fields) >= 6:
            rows.append(dict(zip(("protocol", "state", "receive_queue", "send_queue",
                                  "local", "peer"), fields)))
    return {"listener_count": len(rows), "listeners": rows[:100]}


def _routes(timeout):
    routes = {}
    errors = {}
    statuses = set()
    for family, flag in (("ipv4", "-4"), ("ipv6", "-6")):
        try:
            routes[family] = json_probe(["ip", flag, "-json", "route", "show"], timeout)
        except ProbeError as exc:
            errors[family] = str(exc)
            statuses.add(exc.status)
    if not routes:
        status = next(iter(statuses)) if len(statuses) == 1 else "error"
        detail = "; ".join(f"{family}: {msg}" for family, msg in errors.items())
        raise ProbeError(detail or "unable to collect routes", status)
    if errors:
        routes["unavailable"] = errors
    return routes


def _updates(timeout):
    if shutil.which("apt"):
        stdout, _ = run_probe(["apt", "list", "--upgradable"], timeout)
        records = []
        for line in stdout.splitlines():
            fields = line.split()
            if len(fields) >= 3 and "/" in fields[0]:
                package, version, architecture, *_ = fields
                name, _, channel = package.partition("/")
                if name and channel:
                    records.append({"name": name, "version": version, "architecture": architecture,
                                    "channel": channel})
        manager = "apt"
    elif (manager := next((tool for tool in ("dnf", "yum") if shutil.which(tool)), None)):
        stdout, code = run_probe([manager, "--cacheonly", "--noplugins", "--quiet", "check-update"],
                                 timeout, allowed=(0, 100))
        records = []
        if code == 100:
            for line in stdout.splitlines():
                if line.strip().lower().startswith("obsoleting packages"):
                    break
                if not line or line.startswith((" ", "\t")):
                    continue
                fields = line.split()
                if len(fields) == 3 and "." in fields[0]:
                    name, architecture = fields[0].rsplit(".", 1)
                    records.append({"name": name, "architecture": architecture,
                                    "version": fields[1], "channel": fields[2]})
    elif shutil.which("pacman"):
        manager = "pacman"
        stdout, stderr, code = run_probe([manager, "-Qu"], timeout, allowed=(0, 1), include_stderr=True)
        if code == 1 and stderr.strip():
            raise ProbeError(f"{manager} exited with status {code}: {stderr.strip()[:500]}")
        records = []
        for line in stdout.splitlines():
            fields = line.split()
            if len(fields) >= 4 and fields[2] == "->":
                records.append({"name": fields[0], "installed_version": fields[1],
                                "version": fields[3]})
    else:
        raise ProbeError("no supported package manager found (apt, dnf, yum, pacman)", "unavailable")
    return {"manager": manager, "source": "local package metadata", "update_count": len(records),
            "updates": records[:100]}


def _kernel_settings():
    known = {
        "aslr": "/proc/sys/kernel/randomize_va_space",
        "ptrace_scope": "/proc/sys/kernel/yama/ptrace_scope",
        "unprivileged_bpf_disabled": "/proc/sys/kernel/unprivileged_bpf_disabled",
        "protected_hardlinks": "/proc/sys/fs/protected_hardlinks",
        "protected_symlinks": "/proc/sys/fs/protected_symlinks",
        "ipv4_forwarding": "/proc/sys/net/ipv4/ip_forward",
    }
    settings = {}
    for name, path in known.items():
        try:
            settings[name] = int(_read(path).strip())
        except (FileNotFoundError, PermissionError, OSError):
            settings[name] = None
    return settings


def _mac(timeout):
    result = {}
    if shutil.which("getenforce"):
        stdout, _ = run_probe(["getenforce"], timeout)
        result["selinux"] = stdout.strip().lower()
    else:
        try:
            result["selinux"] = "enforcing" if _read("/sys/fs/selinux/enforce").strip() == "1" else "permissive"
        except (FileNotFoundError, PermissionError, OSError):
            result["selinux"] = "unknown"
    try:
        enabled = _read("/sys/module/apparmor/parameters/enabled").strip() == "Y"
        result["apparmor"] = "enabled" if enabled else "disabled"
    except (FileNotFoundError, PermissionError, OSError):
        result["apparmor"] = "unknown"
    try:
        status = _read("/proc/self/attr/current").strip("\x00\n ")
    except (FileNotFoundError, PermissionError, OSError, ValueError):
        status = None
    result["process_label"] = status
    return result


def cli(argv):
    parser = argparse.ArgumentParser(prog="ic ops", description="Read-only Linux diagnostics")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("health", "diagnose", "service", "logs", "network", "storage", "updates", "audit"):
        command = commands.add_parser(name)
        probe_options(command)
        if name in ("health", "diagnose", "storage"):
            command.add_argument("--cwd", type=Path, help="inspect the filesystem containing this directory")
        if name in ("service", "logs"):
            command.add_argument("service", type=_unit, metavar="NAME")
        if name == "logs":
            command.add_argument("--since", type=_since, required=True,
                                 help="systemd time expression, e.g. '1 hour ago'")
            command.add_argument("--lines", type=bounded_int(1, 1000), default=100)
    args = parser.parse_args(argv)
    STATE.JSON_MODE = args.json
    policy.require_valid(getattr(args, "cwd", None))
    if getattr(args, "cwd", None):
        operations.set_cwd(args.cwd)
    duration = args.timeout
    name = args.command
    target = platform.node()
    if platform.system() != "Linux":
        return report_checks("ops " + name, [{"name": "linux", "status": "unavailable",
                             "detail": "Linux is required for this command"}],
                             args.json, target=target)

    filesystem = ("filesystem", lambda: operations.inspect_host("disk")["disk"])
    storage = [
        filesystem,
        ("block_devices", lambda: json_probe(
            ["lsblk", "--json", "--bytes", "--output", "NAME,TYPE,SIZE,FSTYPE,MOUNTPOINT"], duration)),
        ("disk_io", _disk_io),
    ]
    network = [
        ("interfaces", lambda: json_probe(["ip", "-json", "address", "show"], duration)),
        ("routes", lambda: _routes(duration)),
        ("listeners", lambda: _listeners(duration)),
    ]
    updates = ("package_updates", lambda: _updates(duration))
    audit = [("mandatory_access_control", lambda: _mac(duration)), ("kernel_settings", _kernel_settings)]
    health = [
        ("system", lambda: operations.inspect_host("system")["system"]),
        ("cpu", _cpu),
        ("memory", lambda: operations.inspect_host("memory")["memory_bytes"]),
        ("pressure", _pressure),
        filesystem,
        ("disk_io", _disk_io),
        ("failed_services", lambda: _failed_services(duration)),
    ]
    reports = {
        "health": health,
        "diagnose": health + storage[1:2] + network + [updates] + audit,
        "network": network,
        "storage": storage,
        "updates": [updates],
        "audit": audit,
    }
    if name == "service":
        probes = [("service", lambda: _service(args.service, duration))]
    elif name == "logs":
        probes = [("journal", lambda: _logs(args.service, args.since, args.lines, duration))]
    else:
        probes = reports[name]
    return report_checks("ops " + name, [check(label, collect) for label, collect in probes],
                         args.json, target=target, partial=len(probes) > 1)
