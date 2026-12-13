"""Provider diagnostics and local, prompt-free inference measurements."""
import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import time

from . import providers
from .state import STATE, _redact
from .tools.common import ensure_private_directory


@contextlib.contextmanager
def metrics():
    path = STATE.HARNESS_HOME / "inference.sqlite"
    ensure_private_directory(path.parent)
    os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
    with contextlib.closing(sqlite3.connect(path, timeout=0.2, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS models(
          provider TEXT, model TEXT, calls INT, errors INT, seconds REAL,
          tokens INT, generated INT, cached INT, cost REAL, priced INT,
          PRIMARY KEY(provider,model))""")
        yield db


def record(runtime, before, seconds, ok):
    if STATE.WORKER_MODE or os.getenv("INDIECODE_METRICS", "1") == "0":
        return
    after = runtime.usage.snapshot()
    provider = runtime.local_state.get("provider", "custom")
    def delta(name):
        return (after[name] or 0) - (before[name] or 0)
    try:
        with metrics() as db:
            db.execute("""INSERT INTO models VALUES(?,?,1,?,?,?,?,?,?,?)
                ON CONFLICT(provider,model) DO UPDATE SET
                calls=calls+1, errors=errors+excluded.errors, seconds=seconds+excluded.seconds,
                tokens=tokens+excluded.tokens, generated=generated+excluded.generated,
                cached=cached+excluded.cached, cost=cost+excluded.cost, priced=priced+excluded.priced""",
                       (provider, runtime.model_id, int(not ok), seconds, delta("total_tokens"),
                        delta("completion_tokens"), delta("cache_read_input_tokens"), delta("cost_usd"),
                        int(bool(delta("requests") and providers._model_price(runtime.model_id)))))
    except (OSError, sqlite3.Error):
        pass  # diagnostics must never cause inference to fail


def gpu():
    if not shutil.which("nvidia-smi"):
        return []
    try:
        fields = "index,name,utilization.gpu,memory.used,memory.total"
        result = subprocess.run(["nvidia-smi", "--query-gpu=" + fields, "--format=csv,noheader,nounits"],
                                capture_output=True, text=True, timeout=3, check=True)
        return [dict(zip(fields.split(","), (v.strip() for v in row.split(","))))
                for row in result.stdout.splitlines()[:128]]
    except (OSError, subprocess.SubprocessError):
        return []


def configure(args):
    if args.base_url:
        STATE.BASE_URL = args.base_url
    if args.provider:
        STATE.PROVIDER_OVERRIDE = args.provider
    providers.load_providers(strict=True)
    providers.load_prices(strict=True)
    if args.model:
        providers.select_model(args.model)


def options(parser):
    parser.add_argument("--provider")
    parser.add_argument("--model", "-m", help="model or @provider:model")
    parser.add_argument("--base-url", help="override env provider endpoint")
    parser.add_argument("--json", action="store_true")


def measure(ref, action, count):
    started = time.monotonic()
    name, model = providers._resolve_model_target(ref)
    result = {"provider": name, "model": model}
    if action == "health":
        listing, error = providers.fetch_models_detail(name, force=True)
        caps = providers.model_capabilities(name, model)
        result.update(ok=not error and model in dict(listing), error=error or None,
                      context_tokens=dict(listing).get(model), capabilities=caps,
                      listed_models=len(listing), gpu=gpu())
    else:
        runtime = providers.RuntimeState.from_ref(ref)
        correct = 0
        for _ in range(count):
            reply, _, _ = providers.chat([{"role": "user", "content": "What is 2+2? Answer with just the number."}],
                                         stream=False, runtime=runtime, retries=1)
            correct += reply.lower().strip(" .\n") in ("4", "four")
        result.update(runtime.usage.snapshot(), ok=correct == count, correct=correct, samples=count)
    elapsed = time.monotonic() - started
    result.update(seconds=round(elapsed, 4))
    if action != "health":
        result["completion_tokens_per_second"] = round(result["completion_tokens"] / max(0.0001, elapsed), 2)
    return result


def cli(argv):
    parser = argparse.ArgumentParser(prog="ic models", description=__doc__)
    parser.add_argument("action", choices=("health", "benchmark", "compare", "stats"))
    parser.add_argument("refs", nargs="*", help="compare two or more model references")
    parser.add_argument("--samples", type=int, choices=range(1, 11), default=1)
    options(parser)
    args = parser.parse_args(argv)
    if args.action == "compare" and (len(args.refs) < 2 or args.model):
        parser.error("compare requires two or more positional model references")
    if args.refs and args.action != "compare":
        parser.error("only compare takes multiple model references")
    if args.action == "stats":
        with metrics() as db:
            rows = [dict(row) for row in db.execute("""SELECT *,round(seconds/calls,3) AS avg_seconds,
                 round(generated/NULLIF(seconds,0),2) AS completion_tokens_per_second
                 FROM models ORDER BY calls DESC""")]
    else:
        configure(args)
        rows = []
        for ref in args.refs or [args.model]:
            try:
                rows.append(measure(ref, args.action, args.samples))
            except Exception as exc:
                rows.append({"model": ref, "ok": False, "error": _redact(exc)})
    for row in rows:
        if args.json:
            print(json.dumps(row))
        else:
            print("  ".join(f"{k}={v}" for k, v in row.items() if v is not None))
    return int(any(not row.get("ok", True) for row in rows))
