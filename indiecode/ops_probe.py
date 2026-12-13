"""Shared limits and output handling for operator diagnostics."""
import argparse
import json
import os
import selectors
import signal
import subprocess
import time

from .state import STATE, _emit, _redact, sanitize_display_text

MAX_OUTPUT = 2 * 1024 * 1024


class ProbeError(RuntimeError):
    def __init__(self, message, status="error"):
        super().__init__(message)
        self.status = status


def bounded_int(low, high):
    def parse(value):
        try:
            number = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("expected an integer") from exc
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f"expected a value from {low} to {high}")
        return number

    return parse


def probe_options(parser, *, limit=False):
    parser.add_argument("--json", action="store_true", help="print a JSON report")
    parser.add_argument("--timeout", type=bounded_int(1, 60), default=10,
                        help="command timeout in seconds (default 10)")
    if limit:
        parser.add_argument("--limit", type=bounded_int(1, 100), default=20,
                            help="maximum records in the report (default 20)")


def run_probe(argv, timeout, *, allowed=(0,), env=None, cwd=None):
    """Run an argv vector with a shared byte cap and a wall-clock deadline."""
    if os.name != "posix":
        raise ProbeError("external diagnostic commands require a POSIX host", "unavailable")
    launch_env = dict(os.environ, LC_ALL="C", TERM="dumb", NO_COLOR="1")
    if env:
        launch_env.update(env)
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=cwd, env=launch_env,
                                start_new_session=True)
    except FileNotFoundError as exc:
        raise ProbeError(f"{argv[0]} is unavailable: {exc.strerror}", "unavailable") from exc
    deadline = time.monotonic() + timeout
    stdout, stderr = bytearray(), bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ, stdout)
            selector.register(proc.stderr, selectors.EVENT_READ, stderr)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ProbeError(f"{argv[0]} timed out after {timeout}s", "timeout")
                for event, _ in selector.select(remaining):
                    chunk = os.read(event.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(event.fileobj)
                        continue
                    if len(stdout) + len(stderr) + len(chunk) > MAX_OUTPUT:
                        raise ProbeError(f"{argv[0]} exceeded the {MAX_OUTPUT} byte output limit")
                    event.data.extend(chunk)
        try:
            code = proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired as exc:
            raise ProbeError(f"{argv[0]} timed out after {timeout}s", "timeout") from exc
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        raise
    finally:
        proc.stdout.close()
        proc.stderr.close()
    if code not in allowed:
        detail = stderr.decode("utf-8", "replace").strip()[:500]
        raise ProbeError(f"{argv[0]} exited with status {code}" + (f": {detail}" if detail else ""))
    return stdout.decode("utf-8", "replace"), code


def json_probe(argv, timeout, **options):
    stdout, _ = run_probe(argv, timeout, **options)
    try:
        return json.loads(stdout)
    except (ValueError, RecursionError) as exc:
        raise ProbeError(f"{argv[0]} returned invalid JSON") from exc


def json_lines(stdout, program):
    try:
        results = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    except (ValueError, RecursionError) as exc:
        raise ProbeError(f"{program} returned invalid JSON lines") from exc
    if not all(isinstance(item, dict) for item in results):
        raise ProbeError(f"{program} returned invalid records")
    return results


def check(name, collect):
    try:
        data = collect()
    except (ProbeError, OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        status = exc.status if isinstance(exc, ProbeError) else "error"
        return {"name": name, "status": status, "detail": str(exc)}
    return {"name": name, "status": "ok", "data": data}


def render(report, as_json):
    STATE.JSON_MODE = as_json
    if as_json:
        _emit(report)
        return
    target = report["target"]
    if isinstance(target, dict):
        target = " ".join(f"{name}={value}" for name, value in target.items())
    print(sanitize_display_text(_redact(f"{report['command']} ({target})")))
    for result in report["checks"]:
        print(sanitize_display_text(_redact(f"{result['name']} [{result['status']}]")))
        if "detail" in result:
            print("  " + sanitize_display_text(_redact(result["detail"])))
        if "data" in result:
            data = json.dumps(result["data"], ensure_ascii=True, indent=2)
            for line in _redact(data).splitlines():
                print("  " + line)


def report_checks(command, checks, as_json, *, target, partial=False):
    ok = any(item["status"] == "ok" for item in checks) if partial else all(
        item["status"] == "ok" for item in checks
    )
    render({"command": command, "target": target, "ok": ok, "checks": checks}, as_json)
    return 0 if ok else 1
