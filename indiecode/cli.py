"""CLI option definitions shared by one-shot and interactive invocations."""
import argparse
from pathlib import Path

from . import operations, workflows
from .state import REASONING_EFFORT_LEVELS, STATE, __version__


def build_arg_parser(command=None) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=f"ic {command}" if command else "ic",
        description="indiecode (indiecode.ai) — an independent, single-file, stdlib-only "
                    "coding-agent harness for OpenAI-compatible endpoints and Anthropic Messages.",
        epilog="Commands: run, plan, review, doctor, inspect, verify, change, " + ", ".join(workflows.COMMANDS) + " (use COMMAND --help). Config: INDIECODE_HOME / INDIECODE_BASE_URL / INDIECODE_MODEL / "
               "INDIECODE_API_KEY / INDIECODE_CWD / INDIECODE_EFFORT / "
               "INDIECODE_CONTEXT_TOKENS / INDIECODE_MODE (legacy HARNESS_* supported); "
               "~/.indiecode/permissions.json for allow/deny rules.")
    p.add_argument("prompt", nargs="*", metavar="PROMPT",
                   help="one-shot prompt; omit for the interactive REPL/TUI")
    if command == "review":
        refs = p.add_mutually_exclusive_group()
        refs.add_argument("--base", help="compare working tree with this Git revision")
        refs.add_argument("--staged", action="store_true", help="review staged changes only")
    p.add_argument("--no-extensions", action="store_true", help="skip plugins, MCP and shell hooks")
    p.add_argument("--cwd", type=Path, help="workspace directory")
    inputs = p.add_mutually_exclusive_group()
    inputs.add_argument("--stdin", action="store_true", help="read one multiline prompt from stdin")
    inputs.add_argument("--prompt-file", type=Path, help="read a UTF-8 prompt from a file")
    p.add_argument("--max-rounds", type=operations.positive_int, help="tool round limit per turn")
    p.add_argument("--recall", action="store_true", help="include relevant project knowledge in model context")
    p.add_argument("--fallback-model", help="opt in to sending context to @provider:model on transient failures")
    p.add_argument("--max-tokens", type=operations.positive_int, help="total reported token budget")
    p.add_argument("--max-cost-usd", type=float, help="estimated cost budget using configured model prices")
    p.add_argument("--repair-attempts", type=int, choices=range(6), default=0,
                   help="extra turns to repair failures from --verify")
    if command == "run":
        p.add_argument("--background", action="store_true", help="enqueue a durable local job")
        p.add_argument("--enqueue-only", action="store_true", default=None, help="leave job for ic jobs work")
        p.add_argument("--idempotency-key", help="avoid duplicate submissions to the job queue")
        p.add_argument("--timeout", type=operations.positive_int, help="background runtime limit in seconds")
        p.add_argument("--idle-timeout", type=operations.positive_int, help="seconds without a job event")
        p.add_argument("--after", type=operations.positive_int, help="delay background start in seconds")
        p.add_argument("--retries", type=int, choices=range(6), help="retry a failed background plan")
    p.add_argument("--verify", metavar="COMMAND", help="require a successful check after a one-shot turn")
    p.add_argument("--verify-timeout", type=operations.positive_int, default=300)
    p.add_argument("-r", "--resume", nargs="?", const="latest", metavar="ID",
                   help="resume the latest session, or a session ID/prefix from /sessions")
    p.add_argument("--json", action="store_true",
                   help="print JSONL events instead of UI output")
    p.add_argument("--rpc", action="store_true", help="serve a bidirectional JSONL session over stdio")
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--plan", action="store_true",
                   help="plan mode: read-only tools only")
    modes.add_argument("--yolo", action="store_true",
                   help="yolo mode: approve everything, no confirmations")
    p.add_argument("--trust", action="store_true",
                   help="trust this project's code-executing resources (mcp.json/"
                        "plugins) for THIS SESSION only; persist with /trust")
    p.add_argument("--no-tui", action="store_true",
                   help="force the readline REPL instead of the full-screen TUI")
    p.add_argument("--no-checkpoint", action="store_true",
                   help="disable per-turn git checkpoints for this run")
    p.add_argument("--provider", metavar="NAME",
                   help="active provider (from providers.json; default: the one "
                        "marked default, else 'env')", dest="provider")
    p.add_argument("-m", "--model", metavar="NAME",
                   help="model name (overrides INDIECODE_MODEL)")
    p.add_argument("--base-url", metavar="URL",
                   help="API base URL (overrides INDIECODE_BASE_URL)")
    p.add_argument("--api-key", metavar="KEY",
                   help="API key (overrides INDIECODE_API_KEY)")
    p.add_argument("--effort", choices=REASONING_EFFORT_LEVELS,
                   help="thinking effort level (overrides INDIECODE_EFFORT)")
    p.add_argument("--codemode", choices=("on", "only", "off"),
                   help="codemode exposure: on (default), only, or off")
    p.add_argument("--serve", action="store_true",
                   help="start the headless agent server (see server.py)")
    p.add_argument("--worker", action="store_true",
                   help=argparse.SUPPRESS)
    p.add_argument("--port", type=int, default=8080,
                   help="server port (with --serve; default: 8080)")
    p.add_argument("--host", default="127.0.0.1",
                   help="server bind host (with --serve; default: 127.0.0.1)")
    p.add_argument("--access-file", help="private JSON server access profiles")
    p.add_argument("--audit-log", help="server access audit path")
    p.add_argument("--api-key-file", metavar="PATH",
                   help="file containing API keys for --serve (one per line)")
    p.add_argument("--sandbox", choices=("docker", "process"),
                   help="worker isolation policy for --serve (host default: docker)")
    p.add_argument("--version", action="version",
                   version=f"indiecode {__version__} (indiecode.ai)")
    return p


def validate_options(parser, command, args):
    """Validate combinations before loading credentials or project extensions."""
    if args.max_cost_usd is not None and not 0 < args.max_cost_usd < float("inf"):
        parser.error("--max-cost-usd must be positive and finite")
    if args.serve and (args.max_tokens or args.max_cost_usd):
        parser.error("usage budgets are local to individual runs")
    if args.fallback_model and (args.worker or args.serve or not args.fallback_model.startswith("@")):
        parser.error("fallback must be a local run option using @provider:model")
    STATE.RECALL = args.recall
    STATE.FALLBACK_MODEL = args.fallback_model
    STATE.BUDGET_FAILURE = ""
    STATE.BUDGET = (args.max_tokens, args.max_cost_usd)
    if args.repair_attempts and args.verify is None:
        parser.error("--repair-attempts requires --verify")
    if command == "run" and not args.background and any(v is not None for v in
            (args.enqueue_only, args.idempotency_key, args.timeout, args.idle_timeout, args.after, args.retries)):
        parser.error("job options require --background")
    if (args.access_file or args.audit_log) and not args.serve:
        parser.error("--access-file and --audit-log require --serve")
    if args.sandbox and not args.serve:
        parser.error("--sandbox selects the worker policy for --serve")
    if args.rpc and (command or args.serve or args.worker or args.prompt or args.prompt_file
                     or args.stdin or args.verify is not None):
        parser.error("--rpc reads requests from stdin and cannot be combined with one-shot or server options")
    if args.plan and args.verify:
        parser.error("--verify requires shell access and cannot be used in plan mode")
    if command in ("plan", "review"):
        if args.yolo or args.verify or args.serve or args.worker:
            parser.error("read-only commands cannot use --yolo, --verify, --serve or --worker")
        args.plan = True
