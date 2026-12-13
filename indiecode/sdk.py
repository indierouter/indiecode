#!/usr/bin/env python3
"""
indiecode Python SDK — client for the indiecode server (indiecode.ai).

Stdlib-only client for creating runs, streaming events, steering, aborting,
resuming sessions, and downloading artifacts.

Usage:
    from indiecode.sdk import Client

    with Client("http://localhost:8080", api_key="...") as client:
        result = client.run("Fix the failing tests", cwd="/repo")
        print(result.text, result.diff)
"""

import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Iterator


@dataclass
class RunResult:
    """Result of a completed run."""
    id: str
    status: str
    text: str
    error: str | None
    cost_usd: float
    tokens_used: int
    diff: str
    session_id: str
    reason: str | None = None
    diff_error: str | None = None
    sandbox: str | None = None


@dataclass
class Run:
    """A running or completed run."""
    id: str
    status: str
    prompt: str
    cwd: str
    model: str | None
    mode: str
    session_id: str
    created_at: str
    started_at: str | None
    finished_at: str | None
    result: str | None
    error: str | None
    cost_usd: float
    tokens_used: int
    _client: "Client"
    sandbox: str | None = None

    def stream_events(self, last_event_id: int | None = None) -> Iterator[dict]:
        """Stream live events, optionally starting after a previous event ID."""
        return self._client._stream_events(self.id, last_event_id)

    def abort(self):
        """Abort the run."""
        self._client._post(f"/v1/runs/{self.id}/abort", {})

    def steer(self, message: str):
        """Send a mid-turn steering message."""
        self._client._post(f"/v1/runs/{self.id}/steer", {"message": message})

    def rewind(self, checkpoint: str = "latest"):
        """Rewind to a checkpoint."""
        return self._client._post(f"/v1/runs/{self.id}/rewind", {"checkpoint": checkpoint})

    def wait(self, timeout: int = 600, poll_interval: float = 1.0) -> RunResult:
        """Wait for the run to complete and return the result."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            data = self._client._get(f"/v1/runs/{self.id}")
            if data["status"] in ("done", "failed", "aborted"):
                artifact = self._client._get(f"/v1/runs/{self.id}/diff")
                return RunResult(
                    id=self.id,
                    status=data["status"],
                    text=data.get("result") or "",
                    error=data.get("error"),
                    cost_usd=data.get("cost_usd", 0.0),
                    tokens_used=data.get("tokens_used", 0),
                    diff=artifact["diff"],
                    session_id=data.get("session_id", ""),
                    reason=data.get("reason"),
                    diff_error=artifact.get("error"),
                    sandbox=data.get("sandbox"),
                )
            time.sleep(poll_interval)
        raise TimeoutError(f"run {self.id} did not complete within {timeout}s")


class Client:
    """indiecode server client."""

    def __init__(self, base_url: str = "http://localhost:8080", api_key: str | None = None,
                 timeout: int = 30):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _get(self, path: str) -> dict:
        req = urllib.request.Request(self.base_url + path, headers=self._headers())
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read())

    def _post(self, path: str, data: dict) -> dict:
        req = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(data).encode(),
            headers=self._headers(),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read())

    def _stream_events(self, run_id: str, last_event_id: int | None = None) -> Iterator[dict]:
        """Resume from the last complete SSE frame after a dropped connection."""
        headers = {**self._headers(), "Accept": "text/event-stream"}
        cursor = str(last_event_id) if last_event_id is not None else None
        retries = 0
        while True:
            if cursor is not None:
                headers["Last-Event-ID"] = cursor
            req = urllib.request.Request(self.base_url + f"/v1/runs/{run_id}/events", headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = []
                    event_id = None
                    for raw in resp:
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        if not line:
                            if data:
                                event = json.loads("\n".join(data))
                                if event_id is not None and event_id != cursor:
                                    cursor = event_id
                                    retries = 0
                                yield event
                                if event.get("type") == "run_finished":
                                    return
                            data.clear()
                            event_id = None
                            continue
                        field, _, value = line.partition(":")
                        value = value.removeprefix(" ")
                        if field == "id":
                            event_id = value
                        elif field == "data":
                            data.append(value)
                raise ConnectionError(f"event stream for run {run_id} ended before completion")
            except urllib.error.HTTPError as error:
                if error.code not in (502, 503, 504) or retries == 3:
                    raise
                error.close()
            except (OSError, http.client.HTTPException):
                if retries == 3:
                    raise
            retries += 1
            time.sleep(0.2 * retries)

    def health(self) -> dict:
        """Check server health."""
        return self._get("/v1/health")

    def models(self) -> list:
        """List available models/providers."""
        return self._get("/v1/models")["models"]

    def runs(self, status: str | None = None, limit: int = 50) -> list:
        """List runs."""
        params = {}
        if status:
            params["status"] = status
        if limit:
            params["limit"] = str(limit)
        path = "/v1/runs" + (f"?{urllib.parse.urlencode(params)}" if params else "")
        return self._get(path)["runs"]

    def run(self, prompt: str, cwd: str | None = None, model: str | None = None,
            mode: str | None = None, effort: str = "", codemode: str = "on",
            timeout: int = 600, max_rounds: int = 60,
            callbacks: dict | None = None, env: dict | None = None,
            secrets: dict | None = None, resources: dict | None = None,
            sandbox: dict | None = None, session_id: str | None = None,
            wait: bool = True) -> RunResult | Run:
        """Create a run using the server's default mode unless explicitly set."""
        data = {
            "prompt": prompt,
            "cwd": cwd,
            "model": model,
            "mode": mode,
            "effort": effort,
            "codemode": codemode,
            "timeout": timeout,
            "max_rounds": max_rounds,
            "callbacks": callbacks,
            "env": env,
            "secrets": secrets,
            "resources": resources,
            "sandbox": sandbox,
            "session_id": session_id,
        }
        return self._start_run("/v1/runs", data, wait=wait, timeout=timeout)

    def _start_run(self, path: str, data: dict, *, wait: bool, timeout: int = 600) -> RunResult | Run:
        resp = self._post(path, data)
        run = Run(
            id=resp["id"],
            status=resp["status"],
            prompt=resp["prompt"],
            cwd=resp["cwd"],
            model=resp.get("model"),
            mode=resp["mode"],
            session_id=resp.get("session_id", ""),
            created_at=resp["created_at"],
            started_at=resp.get("started_at"),
            finished_at=resp.get("finished_at"),
            result=resp.get("result"),
            error=resp.get("error"),
            cost_usd=resp.get("cost_usd", 0.0),
            tokens_used=resp.get("tokens_used", 0),
            _client=self,
            sandbox=resp.get("sandbox"),
        )
        if wait:
            return run.wait(timeout=timeout + self.timeout)
        return run

    def sessions(self) -> list:
        """List sessions."""
        return self._get("/v1/sessions")["sessions"]

    def session(self, session_id: str) -> dict:
        """Get session messages."""
        return self._get(f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}")

    def resume(self, session_id: str, prompt: str, cwd: str | None = None,
               model: str | None = None, mode: str | None = None, wait: bool = True, *,
               sandbox: dict | None = None) -> RunResult | Run:
        """Resume a session with a new prompt."""
        path = f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}/resume"
        data = {"prompt": prompt, "cwd": cwd, "model": model, "mode": mode}
        if sandbox is not None:
            data["sandbox"] = sandbox
        return self._start_run(path, data, wait=wait)


# ---------------------------------------------------------------- CLI

def main():
    """Simple CLI for the SDK."""
    import argparse
    parser = argparse.ArgumentParser(description="indiecode SDK CLI")
    parser.add_argument("--server", default="http://localhost:8080", help="server URL")
    parser.add_argument("--api-key", default=os.environ.get("INDIECODE_SERVER_API_KEY"),
                        help="API key (defaults to INDIECODE_SERVER_API_KEY)")
    parser.add_argument("prompt", nargs="?", help="prompt to run")
    parser.add_argument("--cwd", help="working directory")
    parser.add_argument("--model", help="model to use")
    parser.add_argument("--mode", choices=("plan", "edit", "yolo"), help="permission mode (default set by server)")
    parser.add_argument("--sandbox", choices=("docker",), help="require a Docker worker")
    parser.add_argument("--no-wait", action="store_true", help="don't wait for completion")
    args = parser.parse_args()

    try:
        with Client(args.server, args.api_key) as client:
            if args.prompt is None:
                print(json.dumps(client.health(), indent=2))
                return
            result = client.run(args.prompt, cwd=args.cwd, model=args.model,
                                mode=args.mode, wait=not args.no_wait,
                                sandbox={"mode": args.sandbox} if args.sandbox else None)
    except urllib.error.HTTPError as error:
        with error:
            try:
                message = json.loads(error.read(16 * 1024)).get("error") or error.reason
            except (ValueError, AttributeError):
                message = error.reason
        print(f"HTTP {error.code}: {message}", file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, http.client.HTTPException) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None

    if args.no_wait:
        print(json.dumps({"id": result.id, "status": result.status}, indent=2))
        return

    if result.text:
        print(result.text)
    if result.diff:
        print("\n--- diff ---")
        print(result.diff)
    if result.diff_error:
        print(result.diff_error, file=sys.stderr)
    if result.status != "done":
        message = result.error or result.reason or result.status
        print(f"Run {result.id} {result.status}: {message}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
