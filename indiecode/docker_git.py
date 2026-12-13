"""Git checkpoint maintenance in an offline Docker worker."""

import json
import os
import re
import selectors
import subprocess
import sys
import time
from pathlib import Path

from .sandbox import DockerSandbox, SandboxError, WORKSPACE, _SESSION_STEM
from .sessions import CKPT_REF_PREFIX


_TIMEOUT = 30
_REQUEST_BYTES = 32 * 1024
_RESPONSE_BYTES = 2 * 1024 * 1024  # Includes JSON escaping of the run diff.
_REWIND_CHARS = 32 * 1024
_REF_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_BOOTSTRAP = """
import os, sys
os.environ.clear()
os.environ.update(PATH='/usr/local/bin:/usr/bin:/bin', HOME='/tmp/home', INDIECODE_HOME='/state')
os.mkdir('/tmp/home', 0o700)
sys.dont_write_bytecode = True
sys.path.insert(0, '/opt/indiecode')
from indiecode.docker_git import _worker_main
_worker_main()
"""


def is_checkpoint_ref(session_id: str | None, ref: str | None) -> bool:
    if not isinstance(session_id, str) or not _SESSION_STEM.fullmatch(session_id):
        return False
    prefix = f"{CKPT_REF_PREFIX}/{session_id}/"
    return (isinstance(ref, str) and ref.startswith(prefix)
            and _REF_NAME.fullmatch(ref[len(prefix):]) is not None)


def run_operation(sandbox: DockerSandbox, cwd: str, operation: str, session_id: str,
                  checkpoint: str) -> dict:
    request = json.dumps({"operation": operation, "cwd": sandbox.workdir(cwd),
                          "session_id": session_id, "checkpoint": checkpoint}).encode() + b"\n"
    if len(request) > _REQUEST_BYTES:
        raise SandboxError("Docker checkpoint request exceeded the input limit")
    worker = None
    proc = None
    try:
        worker = sandbox.worker(cwd, "edit", None, _TIMEOUT)
        proc = worker.start(script=_BOOTSTRAP)
        response = _exchange(proc, request)
    except subprocess.TimeoutExpired:
        raise SandboxError("Docker checkpoint operation timed out") from None
    except (OSError, subprocess.SubprocessError):
        raise SandboxError("could not run the Docker checkpoint operation") from None
    finally:
        try:
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                finally:
                    for stream in (proc.stdin, proc.stdout, proc.stderr):
                        stream.close()
        finally:
            if worker is not None:
                worker.close()
    if worker.removal_error:
        raise SandboxError(worker.removal_error)
    try:
        result = json.loads(response)
    except (ValueError, RecursionError):
        raise SandboxError("Docker checkpoint worker returned an invalid response") from None
    field = "diff" if operation == "diff" else "rewound"
    if (not isinstance(result, dict) or result.keys() - {field, "error"}
            or (field in result and not isinstance(result[field], str))
            or (result.get("error") is not None and not isinstance(result["error"], str))
            or (field not in result and not result.get("error"))):
        raise SandboxError("Docker checkpoint worker returned an invalid response")
    return result


def _exchange(proc: subprocess.Popen, request: bytes) -> bytearray:
    """Send the request while draining both pipes under one deadline."""
    deadline = time.monotonic() + _TIMEOUT
    response = bytearray()
    remaining = memoryview(request)
    with selectors.DefaultSelector() as pipes:
        pipes.register(proc.stdin, selectors.EVENT_WRITE)
        pipes.register(proc.stdout, selectors.EVENT_READ)
        pipes.register(proc.stderr, selectors.EVENT_READ)
        while pipes.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(proc.args, _TIMEOUT)
            for key, _ in pipes.select(left):
                stream = key.fileobj
                if stream is proc.stdin:
                    remaining = remaining[os.write(key.fd, remaining[:4096]):]
                    if remaining:
                        continue
                else:
                    chunk = os.read(key.fd, 64 * 1024)
                    if chunk:
                        if stream is proc.stdout:
                            if len(response) + len(chunk) > _RESPONSE_BYTES:
                                raise SandboxError("Docker checkpoint response exceeded the output limit")
                            response.extend(chunk)
                        continue
                pipes.unregister(stream)
                stream.close()
    if proc.wait(timeout=max(0, deadline - time.monotonic())):
        raise SandboxError("Docker checkpoint worker failed")
    return response


def _worker_main():
    from .server import RequestError, _capture_diff, _resolve_checkpoint, _rewind_checkpoint, _workspace

    data = json.loads(sys.stdin.buffer.readline(_REQUEST_BYTES + 1))
    cwd, session_id, checkpoint = data["cwd"], data["session_id"], data["checkpoint"]
    try:
        if os.getcwd() != cwd:
            raise RequestError("the Docker workspace directory changed before checkpoint maintenance")
        _workspace(Path(WORKSPACE), cwd)
        if not isinstance(session_id, str) or not _SESSION_STEM.fullmatch(session_id):
            raise RequestError("no checkpoints for this session")
        if data["operation"] == "diff" and is_checkpoint_ref(session_id, checkpoint):
            baseline = _resolve_checkpoint(cwd, checkpoint)
            if baseline is None:
                raise RequestError("could not resolve the run checkpoint")
            diff, error = _capture_diff(cwd, baseline)
            result = {"diff": diff, "error": error}
        elif data["operation"] == "rewind":
            rewound = _rewind_checkpoint(cwd, session_id, checkpoint)
            if len(rewound) > _REWIND_CHARS:
                rewound = rewound[:_REWIND_CHARS] + "\n[output truncated]"
            result = {"rewound": rewound}
        else:
            raise RequestError("invalid checkpoint operation")
    except RequestError as error:
        result = {"error": str(error)}
    print(json.dumps(result), flush=True)
