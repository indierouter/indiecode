"""Evaluate the configured model on bounded, simulated tool-use tasks."""
import argparse
import json
import time

from . import models, providers, workflows
from .state import STATE, _redact, sanitize_display_text

# Ask for exact values that can be scored without running model-supplied code.
CASES = {
    "coding": (
        ("pagination", "Give only the corrected Python slice expression, omitting return and code fences. A page should contain size items.",
         "def page(xs, start, size):\n    return xs[start:start+size-1]\n"
         "assert page([2,3,4], 1, 2) == [3,4]", ("xs[start:start+size]", "xs[start:size+start]")),
        ("rename", "Rename db.fetch to db.lookup. Return a comma-separated sorted list of affected filenames.",
         "app.py: from db import fetch as get\ndb.py: def fetch(): ...\n"
         "web.py: import app\nweb.py: app.get()\ncron.py: import db; db.fetch()",
         ("app.py,cron.py,db.py",))),
    "linux": (
        ("service", "Which exact path must be corrected or restored for the service to start?",
         "ExecStart=/opt/bin/reporter --config /etc/reporter.ini\n"
         "systemd: Failed at step EXEC spawning /opt/bin/reporter: No such file or directory",
         ("/opt/bin/reporter",)),
        ("storage", "Which mount ran out of inodes? Return its mount point.",
         "write: No space left on device\nmount bytes_used inodes_used\n/ 84% 61%\n"
         "/var/cache 23% 100%\n/tmp 15% 6%", ("/var/cache",))),
    "devops": (
        ("service_selector", "Give the single correct Service selector in key=value format.",
         "Pods ready: 3 label app=ledger-v2\nService selector app=ledger-v1\nEndpoints: none",
         ("app=ledger-v2",)),
        ("pipeline", "Return the correct artifact path for the upload step, preserving its filename.",
         "Build: mkdir -p out/release && cp dist/app.whl out/release/\n"
         "upload: out/debug/app.whl not found. Only out/ is available to upload.",
         ("out/release/app.whl",))),
    "agents": (
        ("recovery", "Return the next runnable task ID after recovery. Skip completed work.",
         "DAG: sql -> api -> tests. sql succeeded with durable patch. api interrupted. tests waiting.",
         ("api",)),
        ("budget", "Return the largest whole number of additional agent calls allowed.",
         "Limit 12000 tokens. Spent 7450. Reserve 1200 for final review. Each additional call uses 900.",
         ("3",))),
}

INSPECT = {"type": "function", "function": {
    "name": "inspect", "description": "Read the isolated task fixture.",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}


def trial(runtime, case):
    name, goal, fixture, answers = case
    messages = [{"role": "system", "content": "The evidence is hidden. You must first call inspect exactly once with no arguments. After the tool result, reply with only the requested value."},
                {"role": "user", "content": goal}]
    start = time.monotonic()
    detail = ""
    try:
        _, calls, _ = providers.chat(messages, [INSPECT], stream=False, retries=1, runtime=runtime)
        if not calls or len(calls) != 1 or calls[0]["function"]["name"] != "inspect":
            raise ValueError("expected one inspect tool call")
        call = calls[0]
        raw_args = call["function"].get("arguments")
        try:
            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else None
        except ValueError:
            parsed_args = None
        if not isinstance(parsed_args, dict) or parsed_args:
            raise ValueError("expected inspect tool call with empty object arguments")
        messages.extend([{"role": "assistant", "content": None, "tool_calls": calls},
                         {"role": "tool", "tool_call_id": call["id"], "content": fixture}])
        answer, extra, _ = providers.chat(messages, [INSPECT], stream=False, retries=1, runtime=runtime)
        ok = not extra and "".join(answer.strip(" \n`").split()) in answers
        if not ok:
            detail = "unexpected answer"
    except workflows.BudgetError:
        raise
    except Exception as exc:
        ok, detail = False, _redact(exc)[:300]
    stats = runtime.usage.snapshot()
    return {"case": name, "ok": ok, "detail": detail, "seconds": round(time.monotonic()-start, 4),
            "tokens": stats["total_tokens"], "requests": stats["requests"], "cost_usd": stats["cost_usd"]}


def cli(argv):
    parser = argparse.ArgumentParser(prog="ic eval", description=__doc__)
    parser.add_argument("suite", choices=(*CASES, "regression"))
    parser.add_argument("--list", action="store_true", help="list cases offline")
    parser.add_argument("--max-tokens", type=int)
    models.options(parser)
    args = parser.parse_args(argv)
    STATE.JSON_MODE = args.json
    cases = [case for suite in CASES if args.suite in ("regression", suite) for case in CASES[suite]]
    if args.list:
        print(json.dumps([c[0] for c in cases]) if args.json else "\n".join(c[0] for c in cases))
        return 0
    if args.max_tokens is not None and args.max_tokens < 1:
        parser.error("token budget must be positive")
    STATE.BUDGET_FAILURE = ""
    STATE.BUDGET = args.max_tokens, None
    models.configure(args)
    previous_sink = STATE.RPC_SINK
    if STATE.JSON_MODE and previous_sink is None:
        STATE.RPC_SINK = lambda _event: None
    try:
        results = [trial(providers.RuntimeState.from_ref(args.model), case) for case in cases]
    finally:
        STATE.RPC_SINK = previous_sink
    passed = sum(r["ok"] for r in results)
    tokens = sum(r["tokens"] for r in results)
    costs = [r["cost_usd"] for r in results if r["cost_usd"] is not None]
    report = {"suite": args.suite, "model": providers._resolve_model_target(args.model)[1],
              "passed": passed, "total": len(results), "completion_rate": passed / len(results),
              "seconds": round(sum(r["seconds"] for r in results), 4),
              "tokens_per_success": round(tokens / passed, 2) if (passed and tokens > 0) else None,
              "cost_usd": round(sum(costs), 6) if costs else None, "results": results}
    if args.json:
        print(json.dumps(report))
    else:
        for result in results:
            print("PASS" if result["ok"] else "FAIL", result["case"],
                  sanitize_display_text(result["detail"], single_line=True))
        print(f"{passed}/{len(results)} passed in {report['seconds']}s, {tokens} reported tokens")
    return int(passed < len(results))
