#!/usr/bin/env python3
"""Opt-in paid smoke check for the native Anthropic Messages adapter."""
import argparse
import http.client
import json
import os
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from indiecode import anthropic


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--model", required=True, help="Anthropic model ID enabled for your API key")
    model = parser.parse_args(argv).model.strip()
    if not model:
        parser.error("--model must be non-empty")
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        parser.error("set ANTHROPIC_API_KEY in the environment")

    payload = anthropic.build_payload([{"role": "user", "content": "Reply with OK."}], None,
                                     model=model, stream=False, max_tokens=32, cache_ttl=None)
    headers = {"Content-Type": "application/json", **anthropic.headers(api_key)}
    try:
        # A fresh HTTPSConnection sends one request and has no redirect or proxy handling.
        with closing(http.client.HTTPSConnection("api.anthropic.com", timeout=30)) as connection:
            connection.request("POST", "/v1/messages", body=json.dumps(payload).encode(), headers=headers)
            with connection.getresponse() as response:
                if response.status != 200:
                    print(f"Anthropic hosted smoke failed with HTTP {response.status}.", file=sys.stderr)
                    return 1
                body = response.read()
    except (http.client.HTTPException, OSError, ValueError):
        print("Anthropic hosted smoke failed to complete the HTTPS request.", file=sys.stderr)
        return 1

    try:
        data = json.loads(body)
        if not isinstance(data, dict) or data.get("error"):
            raise ValueError("invalid message response")
        reply, calls, _ = anthropic.parse_reply(data.get("content"), data.get("stop_reason"))
        usage = anthropic.normalize_usage(data.get("usage"), cache_ttl=None)
        counts = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if not reply.strip() or calls or not all(type(count) is int and count > 0 for count in counts):
            raise ValueError("missing text or token usage")
    except (RuntimeError, TypeError, ValueError):
        print("Anthropic hosted smoke received an invalid reply or missing token usage.", file=sys.stderr)
        return 1

    print(f"Anthropic hosted smoke passed with {counts[0]} input tokens and {counts[1]} output tokens.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
