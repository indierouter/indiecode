"""Capability-gated Python orchestration tool (codemode).

Scripts cannot import modules, open files, or touch dunder internals — they
reach the workspace ONLY through `tools.*` (which enforces permissions, plan
mode, hooks, file locks, and stale-file guards), filter/aggregate results in
Python, and emit distilled output.
"""
import ast
import difflib
import json
import itertools
import math
import re
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from .execution_context import _TOOL_CONTEXT, _tool_context
from .mcp import _sanitize_tool_name
from .permissions import READ_ONLY_TOOLS
from .state import MAX_BYTES, STATE
from .tools.common import ToolResult
from .tools.file_ops import spool_output

CODEMODE_MAX_WORKERS = 2
CODEMODE_SEMAPHORE = threading.Semaphore(CODEMODE_MAX_WORKERS)
CODEMODE_STORE_MAX_ITEM = 262_144
CODEMODE_STORE_MAX_TOTAL = 1_048_576
CODEMODE_MAX_CALLS = 10_000
CODEMODE_MAX_TOOL_CALLS = 256

_CODEMODE_SAFE_BUILTINS = {
    "abs": abs, "all": all, "any": any, "bool": bool, "dict": dict,
    "divmod": divmod, "enumerate": enumerate, "filter": filter, "float": float,
    "frozenset": frozenset, "int": int, "isinstance": isinstance, "len": len,
    "list": list, "map": map, "max": max, "min": min, "pow": pow, "range": range,
    "repr": repr, "reversed": reversed, "round": round, "set": set,
    "slice": slice, "sorted": sorted, "str": str, "sum": sum, "tuple": tuple,
    "zip": zip, "True": True, "False": False, "None": None,
    "Exception": Exception, "RuntimeError": RuntimeError,
    "ValueError": ValueError, "KeyError": KeyError,
    "IndexError": IndexError, "TypeError": TypeError, "ZeroDivisionError": ZeroDivisionError,
}


def _strip_code_fence(code: str) -> str:
    s = code.strip()
    m = re.match(r"^```(?:python|py)?\s*\n([\s\S]*?)\n```\s*$", s)
    return m.group(1) if m else code


def _parse_codemode_options(code: str) -> tuple:
    """Parse optional first non-empty line `# @options: {"timeout": 60, "max_output_chars": 40000}`."""
    lines = code.lstrip("\r\n").splitlines()
    for idx, ln in enumerate(lines):
        m = re.match(r"^\s*(?:#|//)\s*@options:\s*(\{.*\})\s*$", ln)
        if m:
            if idx != 0:
                raise ValueError("@options must appear on the first non-empty line of the codemode script")
            opts = json.loads(m.group(1))
            if not isinstance(opts, dict):
                raise ValueError("@options must be a JSON object")
            return opts, "\n".join(lines[1:])
    return {}, code


def _compile_codemode(code: str):
    """AST-validate and compile `code` wrapped in `def _cm_main():` so top-level
    `return` works and imports / dunder sandbox escapes are rejected up front."""
    tree = ast.parse(code, "<codemode>", "exec")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            raise ValueError(
                "imports are disabled in codemode; use `tools.<name>(...)` plus preloaded "
                "`json`, `re`, `math`, `difflib`, `parallel`, `store`, `load`, `search_tools`")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise ValueError(f"dunder identifier '{node.id}' is not allowed in codemode")
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            raise ValueError(f"dunder attribute '{node.attr}' is not allowed in codemode")
    fn_def = ast.FunctionDef(
        name="_cm_main",
        args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]),
        body=tree.body or [ast.Pass()],
        decorator_list=[],
        lineno=1, col_offset=0,
    )
    mod = ast.Module(body=[fn_def], type_ignores=[])
    ast.fix_missing_locations(mod)
    return compile(mod, "<codemode>", "exec")


class _CodemodeExit(Exception):
    pass


def tool_codemode(code: str, timeout: int = 120):
    """Run a capability-gated Python orchestration script calling session tools."""
    from . import core as _core

    if not isinstance(code, str) or not code.strip():
        return ToolResult.failure("ERROR: codemode requires non-empty Python `code`")
    ctx = _tool_context()
    if ctx.get("in_codemode"):
        return ToolResult.failure("ERROR: codemode scripts cannot invoke codemode recursively")
    abort_evt = ctx.get("abort_evt")
    event_queue = ctx.get("event_queue")
    capabilities = ctx.get("capabilities") or _core.current_capabilities()
    runtime = ctx.get("runtime")
    allowed_tools = ctx.get("allowed_tools")
    session = runtime.session if runtime is not None else None

    clean_code = _strip_code_fence(code)
    try:
        opts, body_code = _parse_codemode_options(clean_code)
        compiled = _compile_codemode(body_code)
    except (SyntaxError, ValueError, json.JSONDecodeError) as e:
        return ToolResult.failure(f"Script failed (0.00s)\nScript error: {type(e).__name__}: {e}")

    try:
        eff_timeout = float(opts.get("timeout", timeout))
        if "timeout_ms" in opts and "timeout" not in opts:
            eff_timeout = float(opts["timeout_ms"]) / 1000
        max_out_chars = int(opts.get("max_output_chars", MAX_BYTES))
        if not math.isfinite(eff_timeout) or eff_timeout <= 0 or max_out_chars <= 0:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        return ToolResult.failure("ERROR: codemode requires positive, finite limits")

    acquired = False
    wait_deadline = time.monotonic() + min(60.0, eff_timeout)
    while not acquired:
        if abort_evt is not None and abort_evt.is_set():
            raise KeyboardInterrupt
        if time.monotonic() >= wait_deadline:
            return ToolResult.failure("Script failed: timed out waiting for a free codemode worker")
        acquired = CODEMODE_SEMAPHORE.acquire(timeout=0.05)

    started = time.monotonic()
    deadline = started + eff_timeout
    class Cancellation:
        def is_set(self):
            return time.monotonic() >= deadline or (abort_evt is not None and abort_evt.is_set())

    cancel = Cancellation()
    tool_calls = itertools.count()

    def check_deadline():
        if abort_evt is not None and abort_evt.is_set():
            raise KeyboardInterrupt
        if time.monotonic() >= deadline:
            raise TimeoutError(f"codemode script timed out after {eff_timeout:g}s")

    def admit_tool():
        check_deadline()
        if next(tool_calls) >= CODEMODE_MAX_TOOL_CALLS:
            raise RuntimeError("codemode tool call limit exceeded")

    text_items: list[str] = []
    console_lines: list[str] = []
    emit_count = [0]

    mode = STATE.PERMISSIONS.get("mode", STATE.MODE)
    visible_schemas = [
        s for s in capabilities.schemas
        if s["function"]["name"] != "codemode"
        and (mode != "plan" or s["function"]["name"] in READ_ONLY_TOOLS)
        and (allowed_tools is None or s["function"]["name"] in allowed_tools)
    ]
    schema_map = {s["function"]["name"]: s["function"] for s in visible_schemas}
    all_tools_list = [{"name": n, "description": fn.get("description", "")}
                      for n, fn in schema_map.items()]

    if session is not None:
        base_store = dict(getattr(session, "codemode_store", None) or {})
    elif runtime is not None:
        base_store = dict(runtime.local_state.get("codemode_store") or {})
    else:
        base_store = {}
    working_store = dict(base_store)
    store_dirty = [False]

    def _untraced(fn, *a, **kw):
        prev = sys.gettrace()
        if prev is not None:
            sys.settrace(None)
        try:
            return fn(*a, **kw)
        finally:
            if prev is not None:
                sys.settrace(prev)

    def _invoke_tool(tname: str, args_tuple: tuple, kwargs_dict: dict, raise_on_err: bool = True):
        if tname == "codemode":
            raise RuntimeError("codemode scripts cannot invoke codemode recursively")
        if args_tuple:
            if len(args_tuple) == 1 and isinstance(args_tuple[0], dict) and not kwargs_dict:
                call_args = args_tuple[0]
            else:
                raise TypeError(f"tools.{tname}() takes keyword arguments or a single dict")
        else:
            call_args = kwargs_dict

        def _run():
            admit_tool()
            tok = _TOOL_CONTEXT.set({**ctx, "in_codemode": True})
            try:
                return _core._execute_one_tool_result(
                    tname, json.dumps(call_args), abort_evt=cancel,
                    event_queue=event_queue, capabilities=capabilities,
                    runtime=runtime, allowed_tools=allowed_tools,
                    session_stem=ctx.get("session_stem") or "")
            finally:
                _TOOL_CONTEXT.reset(tok)

        res = _untraced(_run)
        check_deadline()
        if raise_on_err and not res.ok:
            raise RuntimeError(res.text)
        return res

    def _make_tool_method(tname: str):
        def _method(*a, **kw):
            return _invoke_tool(tname, a, kw, raise_on_err=True).text
        return _method

    tool_attrs = {_sanitize_tool_name(n): _make_tool_method(n)
                  for n in capabilities.tools if n != "codemode"}

    def _try_call(tname: str, *a, **kw):
        res = _invoke_tool(tname, a, kw, raise_on_err=False)
        return {"ok": res.ok, "output": res.text, "metadata": res.metadata}

    tool_attrs["try_call"] = _try_call
    tools_ns = types.SimpleNamespace(**tool_attrs)

    def _parallel(calls, max_workers: int = 8):
        def _run_batch():
            calls_list = list(itertools.islice(calls, CODEMODE_MAX_TOOL_CALLS + 1))
            if len(calls_list) > CODEMODE_MAX_TOOL_CALLS:
                raise ValueError("parallel batch exceeds tool call limit")
            if not calls_list:
                return []
            workers = max(1, min(int(max_workers or 8), 8, len(calls_list)))
            if any(getattr(STATE, "BUDGET", ())):
                workers = 1
            elif any(isinstance(it, (tuple, list)) and it and str(it[0]) == "task" for it in calls_list):
                workers = min(workers, _core.workflows.task_parallelism(len(calls_list)))
            out = [None] * len(calls_list)

            def _one(idx, item):
                if not isinstance(item, (tuple, list)) or len(item) != 2:
                    raise ValueError("parallel() items must be (tool_name, args_dict) pairs")
                admit_tool()
                tname, targs = item
                if tname == "codemode":
                    return {"tool": tname, "ok": False, "output": "ERROR: recursive codemode blocked"}
                tok = _TOOL_CONTEXT.set({**ctx, "in_codemode": True})
                try:
                    r = _core._execute_one_tool_result(
                        str(tname), json.dumps(targs or {}), abort_evt=cancel,
                        event_queue=event_queue, capabilities=capabilities,
                        runtime=runtime, allowed_tools=allowed_tools,
                        session_stem=ctx.get("session_stem") or "")
                    return {"tool": str(tname), "ok": r.ok, "output": r.text, "metadata": r.metadata}
                finally:
                    _TOOL_CONTEXT.reset(tok)

            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {ex.submit(_one, i, it): i for i, it in enumerate(calls_list)}
                for fut, i in ((f, futs[f]) for f in futs):
                    out[i] = fut.result()
            return out

        result = _untraced(_run_batch)
        check_deadline()
        return result

    def _bump_emit():
        emit_count[0] += 1
        if emit_count[0] > CODEMODE_MAX_CALLS:
            raise RuntimeError(f"codemode output call limit exceeded ({CODEMODE_MAX_CALLS})")

    def _emit_text(val):
        _bump_emit()
        if isinstance(val, str):
            text_items.append(val)
        else:
            text_items.append(_untraced(json.dumps, val, indent=2, default=str))

    def _emit_log(*vals):
        _bump_emit()
        console_lines.append(" ".join(v if isinstance(v, str) else str(v) for v in vals))

    def _filter_store_value(val):
        if isinstance(val, str):
            return _core.workflows.filter_output(val)
        if isinstance(val, list):
            return [_filter_store_value(v) for v in val]
        if isinstance(val, dict):
            out = {}
            for dk, dv in val.items():
                fk = _core.workflows.filter_output(str(dk))
                fv = _filter_store_value(dv)
                if isinstance(fv, str):
                    probe = json.dumps({fk: fv})
                    scrubbed = _core.workflows.filter_output(probe)
                    if scrubbed != probe:
                        try:
                            fv = next(iter(json.loads(scrubbed).values()))
                        except (ValueError, StopIteration):
                            fv = "[redacted]"
                out[fk] = fv
            return out
        return val

    def _store_fn(key: str, value=None):
        k = _core.workflows.filter_output(str(key))
        if value is None:
            if k in working_store:
                del working_store[k]
                store_dirty[0] = True
            return None
        raw_enc = _untraced(json.dumps, value)
        if len(raw_enc) > CODEMODE_STORE_MAX_ITEM:
            raise ValueError(f"store('{k}') exceeds {CODEMODE_STORE_MAX_ITEM} char limit")
        filtered_val = _untraced(_filter_store_value, json.loads(raw_enc))
        if isinstance(filtered_val, str):
            probe = json.dumps({k: filtered_val})
            scrubbed = _untraced(_core.workflows.filter_output, probe)
            if scrubbed != probe:
                try:
                    filtered_val = next(iter(json.loads(scrubbed).values()))
                except (ValueError, StopIteration):
                    filtered_val = "[redacted]"
        enc = _untraced(json.dumps, filtered_val)
        if len(enc) > CODEMODE_STORE_MAX_ITEM:
            raise ValueError(f"store('{k}') exceeds {CODEMODE_STORE_MAX_ITEM} char limit")
        candidate = {**working_store, k: json.loads(enc)}
        if len(_untraced(json.dumps, candidate)) > CODEMODE_STORE_MAX_TOTAL:
            raise ValueError(f"codemode store exceeds {CODEMODE_STORE_MAX_TOTAL} total char limit")
        working_store[k] = candidate[k]
        store_dirty[0] = True
        return working_store[k]

    def _load_fn(key: str, default=None):
        val = working_store.get(str(key), default)
        return _untraced(lambda v: json.loads(json.dumps(v)), val) if val is not default else default

    def _search_tools(query: str, limit: int = 8):
        terms = [t for t in re.split(r"\W+", str(query).lower()) if t]
        scored = []
        for item in all_tools_list:
            hay_n = item["name"].lower()
            hay_d = item["description"].lower()
            score = sum((3 if t in hay_n else 0) + (1 if t in hay_d else 0) for t in terms)
            if score > 0 or not terms:
                scored.append((-score, item["name"], item))
        scored.sort()
        return [it for _, _, it in scored[:max(1, int(limit or 8))]]

    def _describe_tool(tname: str):
        fn = schema_map.get(str(tname))
        return dict(fn) if fn is not None else None

    def _exit_fn():
        raise _CodemodeExit()

    console_ns = types.SimpleNamespace(
        log=_emit_log, info=_emit_log, warn=_emit_log, error=_emit_log, debug=_emit_log)
    json_ns = types.SimpleNamespace(loads=json.loads, dumps=json.dumps)
    re_ns = types.SimpleNamespace(
        search=re.search, match=re.match, fullmatch=re.fullmatch,
        findall=re.findall, finditer=re.finditer, sub=re.sub, split=re.split,
        compile=re.compile, escape=re.escape,
        IGNORECASE=re.IGNORECASE, MULTILINE=re.MULTILINE, DOTALL=re.DOTALL)
    difflib_ns = types.SimpleNamespace(
        unified_diff=difflib.unified_diff, get_close_matches=difflib.get_close_matches)
    math_ns = types.SimpleNamespace(
        ceil=math.ceil, floor=math.floor, sqrt=math.sqrt, log=math.log, pi=math.pi)

    builtins_env = {**_CODEMODE_SAFE_BUILTINS, "print": _emit_log}
    ns = {
        "__builtins__": builtins_env,
        "tools": tools_ns,
        "parallel": _parallel,
        "text": _emit_text,
        "log": _emit_log,
        "console": console_ns,
        "exit": _exit_fn,
        "store": _store_fn,
        "load": _load_fn,
        "ALL_TOOLS": list(all_tools_list),
        "search_tools": _search_tools,
        "describe_tool": _describe_tool,
        "json": json_ns,
        "re": re_ns,
        "math": math_ns,
        "difflib": difflib_ns,
    }

    steps = [0]

    def _tracer(frame, event, _arg):
        if event in ("line", "call") and frame.f_code.co_filename == "<codemode>":
            steps[0] += 1
            if (steps[0] & 63) == 0:
                check_deadline()
        return _tracer

    script_err = None
    try:
        exec(compiled, ns)
        prev_trace = sys.gettrace()
        sys.settrace(_tracer)
        try:
            ret_val = ns["_cm_main"]()
            if ret_val is not None:
                _emit_text(ret_val)
        except _CodemodeExit:
            pass
        finally:
            sys.settrace(prev_trace)
        check_deadline()
    except KeyboardInterrupt:
        if (abort_evt is not None and abort_evt.is_set()) or time.monotonic() < deadline:
            raise
        script_err = f"codemode script timed out after {eff_timeout:g}s"
    except Exception as e:
        script_err = f"{type(e).__name__}: {e}"
    finally:
        CODEMODE_SEMAPHORE.release()

    elapsed = time.monotonic() - started
    if script_err is None and store_dirty[0]:
        if session is not None:
            session.codemode_store = dict(working_store)
            session.append({"type": "codemode_store", "store": working_store})
        elif runtime is not None:
            runtime.local_state["codemode_store"] = dict(working_store)

    sections = []
    header = f"Script {'failed' if script_err else 'completed'} ({elapsed:.2f}s)"
    sections.append(header)
    if len(text_items) == 1:
        sections.append(text_items[0])
    elif len(text_items) > 1:
        for i, item in enumerate(text_items, 1):
            sections.append(f"==> text {i}/{len(text_items)} <==\n{item}")
    if console_lines:
        sections.append("<console_output>\n" + "\n".join(console_lines) + "\n</console_output>")
    if script_err is not None:
        sections.append(f"Script error: {script_err}")

    full_out = _core.workflows.filter_output("\n".join(sections))
    if len(full_out) > max_out_chars:
        spool_path = spool_output(full_out, tag="codemode")
        head_n = int(max_out_chars * 0.7)
        tail_n = int(max_out_chars * 0.25)
        omitted = len(full_out) - head_n - tail_n
        full_out = (full_out[:head_n]
                    + f"\n\n[... {omitted} chars omitted; full output saved to {spool_path} ...]\n\n"
                    + (full_out[-tail_n:] if tail_n else ""))
    if script_err is not None:
        return ToolResult.failure(full_out)
    return ToolResult(full_out, ok=True)


CODEMODE_SCHEMA = {"type": "function", "function": {
    "name": "codemode",
    "description": (
        "Execute a capability-gated Python orchestration script that calls session tools "
        "in loops or in parallel and filters large outputs before returning distilled results. "
        "No `import` or dunder access; reach the workspace ONLY via `tools.<name>(**kwargs)` "
        "(e.g. `tools.search(pattern='TODO', format='json')`, `tools.read(path='a.py')`, "
        "`tools.edit(...)`), `tools.try_call(name, **kwargs)`, or "
        "`parallel([('read', {'path': p}) for p in paths])`. "
        "Helpers: `text(val)` or top-level `return val`, `log(...)`, `store(k, v)`/`load(k)`, "
        "`ALL_TOOLS`, `search_tools(query)`, `describe_tool(name)`, `json`, `re`, `math`, `difflib`."),
    "parameters": {"type": "object", "properties": {
        "code": {"type": "string", "description": "raw Python script body (top-level `return` supported)"},
        "timeout": {"type": "integer", "description": "timeout in seconds (default 120)"},
    }, "required": ["code"]}}}
