"""Local source index, dependency graph and test suggestions without executing project code."""
import argparse
import ast
import hashlib
import heapq
import io
import json
import os
import posixpath
import re
import stat
import sys
import tokenize
from bisect import bisect_left
from collections import defaultdict, deque
from pathlib import Path, PurePosixPath

from .tools.common import file_lock, write_private_text


_SCHEMA = 1
_MAX_ENTRIES = 40000
_MAX_FILES = 5000
_MAX_FILE_BYTES = 256 * 1024
_MAX_SCAN_BYTES = 48 * 1024 * 1024
_MAX_CACHE_BYTES = 12 * 1024 * 1024
_MAX_FILE_RECORDS = 150
_MAX_DEPENDENCIES = 200
_SKIP_DIRS = {"__pycache__", "bower_components", "build", "coverage", "dist", "node_modules",
              "site-packages", "target", "vendor", "venv", "virtualenv"}
_PYTHON = (".py", ".pyi")
_SCRIPT = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
_C = (".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".m", ".mm")
_LANGUAGES = {suffix: language for suffixes, language in (
    (_PYTHON, "python"), (_SCRIPT, "javascript/typescript"), (_C, "c/c++/objective-c"),
) for suffix in suffixes}
_ACTIONS = ("status", "symbols", "dependencies", "impact", "tests")
_JS_TOKENS = re.compile(
    r"(?P<comment>//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z))|"
    r"(?P<string>\"(?:\\[\s\S]|[^\"\\\r\n])*\"|'(?:\\[\s\S]|[^'\\\r\n])*')|"
    r"(?P<template>`(?:\\[\s\S]|[^`\\])*`)|(?P<name>[$A-Za-z_][$\w]*)|(?P<punct>\S)"
)
_JS_REGEX = re.compile(r"/(?:\\[^\r\n]|\[(?:\\[^\r\n]|[^\]\\\r\n])*\]|[^/\\\[\r\n])+/[A-Za-z]*")
_JS_REGEX_PREV_PUNCT = set("=([{,:;!?&|^~+-*%<>/")
_JS_REGEX_PREV_KEYWORDS = {
    "return", "case", "throw", "in", "of", "typeof", "void",
    "delete", "new", "yield", "await", "else", "do", "export", "default",
}
_JS_DECLARATIONS = {"function", "class", "interface", "enum", "type", "const", "let", "var"}
_JS_MODIFIERS = {"export", "default", "declare", "async", "abstract"}
_C_DIRECTIVES = re.compile(r'^\s*#\s*include\s*"([^"\r\n]+)"', re.MULTILINE)
_C_COMMENTS = re.compile(r'//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z)|"(?:\\.|[^"\\\r\n])*"')
_COMMENT_TEXT = re.compile(r"[^\r\n]")


def _python_index(source):
    tree = ast.parse(source)
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend([0, name.name] for name in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imports.append([node.level, module])
            imports.extend([node.level, f"{module}.{name.name}".lstrip(".")]
                           for name in node.names if name.name != "*")
    symbols = []
    pending = deque((node, "", "module") for node in tree.body)
    while pending:
        node, scope, parent_kind = pending.popleft()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            kind = "class" if isinstance(node, ast.ClassDef) else "function"
            symbols.append([f"{scope}{node.name}", kind, node.lineno])
            pending.extend((child, f"{scope}{node.name}.", kind) for child in node.body)
        elif parent_kind != "function" and isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            symbols.extend([f"{scope}{target.id}", "variable", target.lineno]
                           for target in targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.stmt):
            pending.extend((child, scope, parent_kind) for child in ast.iter_child_nodes(node)
                           if isinstance(child, (ast.stmt, ast.ExceptHandler, ast.match_case)))
        elif isinstance(node, (ast.ExceptHandler, ast.match_case)):
            pending.extend((child, scope, parent_kind) for child in node.body)
    return symbols, imports


def _tokenize_script(source):
    tokens = []
    pos = 0
    end = len(source)
    prev_kind = None
    prev_text = None
    prev_end = 0
    failed_regex_eol = -1
    while pos < end:
        match = _JS_TOKENS.search(source, pos)
        if match is None:
            break
        kind = match.lastgroup
        if kind == "comment":
            pos = match.end()
            continue
        text = match.group()
        start = match.start()
        if kind == "punct" and text == "/" and start >= failed_regex_eol:
            is_postfix_inc_dec = (
                prev_kind == "punct"
                and prev_text in "+-"
                and len(tokens) >= 2
                and tokens[-2][0] == "punct"
                and tokens[-2][1] == prev_text
                and tokens[-2][2] + 1 == tokens[-1][2]
            )
            can_start_regex = (
                prev_kind is None
                or (prev_kind == "punct" and prev_text in _JS_REGEX_PREV_PUNCT and not is_postfix_inc_dec)
                or (prev_kind == "punct" and prev_text == "}" and "\n" in source[prev_end:start])
                or (prev_kind == "name" and prev_text in _JS_REGEX_PREV_KEYWORDS)
            )
            if can_start_regex:
                regex_match = _JS_REGEX.match(source, start)
                if regex_match is not None:
                    regex_text = regex_match.group()
                    tokens.append(("regex", regex_text, start))
                    prev_kind, prev_text, prev_end = "regex", regex_text, regex_match.end()
                    pos = regex_match.end()
                    continue
                nl = source.find("\n", start)
                failed_regex_eol = end if nl < 0 else nl
        tokens.append((kind, text, start))
        prev_kind, prev_text, prev_end = kind, text, match.end()
        pos = match.end()
    return tokens


def _script_index(source):
    tokens = _tokenize_script(source)
    newlines = [match.start() for match in re.finditer("\n", source)]
    imports = []
    symbols = []
    depth = 0
    for i, (kind, name, start_offset) in enumerate(tokens):
        if kind == "punct":
            if name == "{":
                depth += 1
            elif name == "}":
                depth = max(0, depth - 1)
            continue
        if kind != "name":
            continue
        following = tokens[i + 1:i + 3]
        if name in {"import", "require"} and len(following) == 2 and following[0][1] == "(":
            candidate = following[1]
        elif name in {"import", "from"} and following:
            candidate = following[0]
        else:
            candidate = None
        if candidate is not None and candidate[0] == "string":
            module = candidate[1][1:-1]
            if (module in {".", ".."} or module.startswith(("./", "../"))) and "\\" not in module:
                imports.append([0, module])
        if name not in _JS_DECLARATIONS or not following:
            continue
        identifier = following[0]
        if name == "function" and identifier[1] == "*" and len(following) == 2:
            identifier = following[1]
        if identifier[0] != "name":
            continue
        line = bisect_left(newlines, start_offset)
        start = newlines[line - 1] + 1 if line else 0
        prefix = source[start:start_offset].split()
        if all(part in _JS_MODIFIERS for part in prefix) and (depth == 0 or "export" in prefix):
            symbol_kind = "variable" if name in {"const", "let", "var"} else name
            symbols.append([identifier[1], symbol_kind, line + 1])
    return symbols, imports


def _index_file(relative, data):
    suffix = PurePosixPath(relative).suffix
    try:
        if suffix in _PYTHON:
            encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
            symbols, imports = _python_index(data.decode(encoding))
        elif suffix in _SCRIPT:
            symbols, imports = _script_index(data.decode("utf-8-sig"))
        else:
            source = data.decode("utf-8-sig")
            source = _C_COMMENTS.sub(lambda match: _COMMENT_TEXT.sub(" ", match[0]) if match[0].startswith("/")
                                     else match[0], source)
            symbols = []
            imports = [[0, module] for module in _C_DIRECTIVES.findall(source)]
    except (SyntaxError, LookupError, ValueError, RecursionError):
        return {"symbols": [], "imports": [], "parsed": False, "truncated": False}
    unique_imports = dict.fromkeys((level, name) for level, name in imports if len(name) <= 512)
    symbols = sorted((symbol for symbol in symbols if len(symbol[0]) <= 512), key=lambda item: item[2])
    return {"symbols": symbols[:_MAX_FILE_RECORDS], "imports": list(unique_imports)[:_MAX_FILE_RECORDS],
            "parsed": True, "truncated": max(len(symbols), len(unique_imports)) > _MAX_FILE_RECORDS}


def _fingerprint(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _read_source(root, relative, fingerprint):
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY"):
        # Walk directory descriptors so a concurrent directory swap cannot follow a symlink.
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(root, directory_flags)
        parts = PurePosixPath(relative).parts
        try:
            for part in parts[:-1]:
                child = os.open(part, directory_flags, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(parts[-1], flags | os.O_NOFOLLOW, dir_fd=parent)
        finally:
            os.close(parent)
    else:
        path = root / relative
        if path.resolve(strict=True) != path:
            return None
        fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or _fingerprint(info) != fingerprint:
            return None
        data = stream.read(_MAX_FILE_BYTES + 1)
        if len(data) > _MAX_FILE_BYTES or _fingerprint(os.fstat(stream.fileno())) != fingerprint:
            return None
        return data


def _load_cache(path):
    try:
        with path.open("rb") as stream:
            data = stream.read(_MAX_CACHE_BYTES + 1)
        if len(data) <= _MAX_CACHE_BYTES:
            record = json.loads(data)
            if isinstance(record, dict) and record.get("schema") == _SCHEMA:
                files = record.get("files")
                if isinstance(files, dict):
                    return files
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _is_cached(entry, fingerprint):
    if not isinstance(entry, dict) or entry.get("fingerprint") != fingerprint:
        return False
    symbols, imports = entry.get("symbols"), entry.get("imports")
    return (isinstance(symbols, list) and isinstance(imports, list)
            and all(isinstance(s, list) and len(s) == 3 and isinstance(s[0], str)
                    and isinstance(s[1], str) and type(s[2]) is int for s in symbols)
            and all(isinstance(i, list) and len(i) == 2 and type(i[0]) is int
                    and isinstance(i[1], str) for i in imports)
            and isinstance(entry.get("parsed"), bool) and isinstance(entry.get("truncated"), bool))


def _scan(root, cached):
    files = {}
    status = {"reused": 0, "read": 0, "skipped": 0, "truncated": False}
    scanned = entries_seen = 0

    def unreadable(_error):
        status["skipped"] += 1

    for folder, dirs, names in os.walk(root, onerror=unreadable):
        dirs[:] = sorted(name for name in dirs if not name.startswith(".") and name not in _SKIP_DIRS)
        visible_names = [name for name in sorted(names) if not name.startswith(".")]
        entries_seen += len(dirs) + len(visible_names)
        if entries_seen > _MAX_ENTRIES:
            status["truncated"] = True
            break
        for name in visible_names:
            if Path(name).suffix not in _LANGUAGES:
                continue
            if len(files) >= _MAX_FILES:
                status["truncated"] = True
                return files, status
            path = Path(folder) / name
            relative = path.relative_to(root).as_posix()
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_FILE_BYTES:
                    status["skipped"] += 1
                    continue
                fingerprint = _fingerprint(info)
                entry = cached.get(relative)
                if _is_cached(entry, fingerprint):
                    status["reused"] += 1
                else:
                    if scanned + info.st_size > _MAX_SCAN_BYTES:
                        status["truncated"] = True
                        continue
                    data = _read_source(root, relative, fingerprint)
                    if data is None:
                        status["skipped"] += 1
                        continue
                    scanned += len(data)
                    status["read"] += 1
                    entry = _index_file(relative, data)
                    entry["fingerprint"] = fingerprint
                files[relative] = entry
            except (OSError, RuntimeError):
                status["skipped"] += 1
    return files, status


def _index(root, cache_dir):
    if cache_dir is None:
        return _scan(root, {})
    key = hashlib.sha256(os.fsencode(root)).hexdigest()
    path = Path(cache_dir) / f"{key}.json"
    with file_lock(path):
        cached = _load_cache(path)
        files, status = _scan(root, cached)
        if set(files) != set(cached) or status["read"]:
            payload = json.dumps({"schema": _SCHEMA, "files": files}, separators=(",", ":"))
            try:
                if len(payload.encode("utf-8")) <= _MAX_CACHE_BYTES:
                    write_private_text(path, payload)
                else:
                    path.unlink(missing_ok=True)
            except OSError:
                # Index queries can still finish with an unwritable cache directory.
                pass
        return files, status


def _python_modules(paths):
    modules = defaultdict(set)
    for path in paths:
        parts = PurePosixPath(path).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        roots = [0] + [index + 1 for index, part in enumerate(parts[:-1]) if part == "src"]
        for start in roots:
            if parts[start:]:
                modules[".".join(parts[start:])].add(path)
    truncated = any(len(paths) > _MAX_DEPENDENCIES for paths in modules.values())
    return {module: sorted(paths)[:_MAX_DEPENDENCIES] for module, paths in modules.items()}, truncated


def _python_targets(path, level, name, modules, candidates):
    parts = name.split(".") if name else []
    if level:
        parent = PurePosixPath(path).parts[:-1]
        if level - 1 > len(parent):
            return set()
        base = "/".join((*parent[:len(parent) - level + 1], *parts))
        return candidates.intersection({f"{base}{ext}" for ext in _PYTHON} |
                                       {posixpath.join(base, f"__init__{ext}") for ext in _PYTHON})
    matches = set()
    for count in range(1, len(parts) + 1):
        module = ".".join(parts[:count])
        options = modules.get(module, ())
        # In a multi-project tree, prefer the nearest conventional src/ root.
        source_dir = posixpath.dirname(path)
        while source_dir and len(options) > 1:
            local = [option for option in options if option.startswith(f"{source_dir}/src/")]
            if local:
                options = local
                break
            source_dir = posixpath.dirname(source_dir)
        matches.update(options)
    return matches


def _script_targets(path, name, candidates):
    base = posixpath.normpath(posixpath.join(posixpath.dirname(path), name))
    if base in candidates:
        return {base}
    root, extension = posixpath.splitext(base)
    if extension in (".js", ".jsx", ".mjs", ".cjs"):
        return candidates.intersection({f"{root}{ext}" for ext in (".ts", ".tsx", ".mts", ".cts")})
    return candidates.intersection({f"{base}{ext}" for ext in _SCRIPT} |
                                   {posixpath.normpath(posixpath.join(base, f"index{ext}")) for ext in _SCRIPT})


def _graph(files, paths):
    all_paths = set(files).union(paths)
    python = {path for path in all_paths if PurePosixPath(path).suffix in _PYTHON}
    scripts = {path for path in all_paths if PurePosixPath(path).suffix in _SCRIPT}
    c_sources = {path for path in all_paths if PurePosixPath(path).suffix in _C}
    modules, truncated = _python_modules(python)
    forward = defaultdict(set)
    reverse = defaultdict(set)
    for path, entry in files.items():
        dependencies = forward[path]
        for level, name in entry["imports"]:
            if path in python:
                targets = _python_targets(path, level, name, modules, python)
            elif path in scripts:
                targets = _script_targets(path, name, scripts)
            else:
                local = posixpath.normpath(posixpath.join(posixpath.dirname(path), name))
                targets = c_sources.intersection({local, name})
            dependencies.update(targets)
        dependencies.discard(path)
        if len(dependencies) > _MAX_DEPENDENCIES:
            truncated = True
            forward[path] = dependencies = set(heapq.nsmallest(_MAX_DEPENDENCIES, dependencies))
        for target in dependencies:
            reverse[target].add(path)
    return forward, reverse, truncated


def _impact(paths, reverse):
    affected = {path: {"path": path, "distance": 0, "via": None} for path in paths}
    pending = deque(paths)
    while pending:
        path = pending.popleft()
        for dependent in sorted(reverse[path]):
            if dependent not in affected:
                affected[dependent] = {"path": dependent, "distance": affected[path]["distance"] + 1,
                                       "via": path}
                pending.append(dependent)
    return affected


def _test_name(path):
    file = PurePosixPath(path)
    stem = file.stem
    if file.suffix in _PYTHON:
        if stem.startswith("test_"):
            return stem[5:]
        if stem.endswith("_test"):
            return stem[:-5]
        if stem == "test":
            return stem
    elif file.suffix in _SCRIPT:
        if stem.endswith((".test", ".spec")):
            return stem.rsplit(".", 1)[0]
        if "__tests__" in file.parts[:-1]:
            return stem
    return None


def _tests(files, paths, affected):
    changed_stems = defaultdict(list)
    for path in paths:
        changed_stems[PurePosixPath(path).stem].append(path)
    matches = []
    for path in sorted(files):
        stem = _test_name(path)
        if stem is None:
            continue
        if path in affected:
            row = affected[path]
            reason = "dependency" if row["distance"] else "changed"
            matches.append({**row, "reason": reason})
        elif stem in changed_stems and stem not in {"__init__", "index"}:
            matches.append({"path": path, "reason": "filename", "distance": None,
                            "via": changed_stems[stem][0]})
    return sorted(matches, key=lambda row: (row["distance"] is None, row["distance"] or 0, row["path"]))


def _validate_paths(paths):
    if not isinstance(paths, (tuple, list)) or len(paths) > 100:
        raise ValueError("Paths must be a list of at most 100 workspace-relative files")
    selected = []
    for path in paths:
        if not isinstance(path, str) or not path or len(path) > 4096 or "\0" in path or "\\" in path:
            raise ValueError("Paths must be workspace-relative filenames")
        relative = PurePosixPath(path)
        if relative.is_absolute() or not relative.parts or ".." in relative.parts or ":" in relative.parts[0]:
            raise ValueError("Paths must be workspace-relative filenames")
        selected.append(relative.as_posix())
    return list(dict.fromkeys(selected))


def query(root, action, *, query="", paths=(), limit=50, cache_dir=None):
    """Return bounded, JSON-compatible static intelligence for one workspace."""
    if action not in _ACTIONS:
        raise ValueError(f"Unknown repository action: {action}")
    if not isinstance(query, str) or len(query) > 512:
        raise ValueError("Symbol query must be a string of at most 512 characters")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Limit must be an integer between 1 and 100")
    selected = _validate_paths(paths)
    if action in ("impact", "tests") and not selected:
        raise ValueError(f"Provide at least one workspace-relative file for {action}")
    root = Path(root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("The workspace must be a directory")
    files, status = _index(root, cache_dir)
    status.update(files=len(files), parse_errors=sum(not entry["parsed"] for entry in files.values()),
                  file_records_truncated=sum(entry["truncated"] for entry in files.values()))
    result = {"action": action, "index": status}
    if action == "status":
        languages = defaultdict(int)
        for path in files:
            languages[_LANGUAGES[PurePosixPath(path).suffix]] += 1
        return {**result, "languages": dict(sorted(languages.items()))}
    if action == "symbols":
        needle = query.casefold()
        total = 0

        def matches():
            nonlocal total
            for path, entry in files.items():
                if selected and path not in selected:
                    continue
                for name, kind, line in entry["symbols"]:
                    folded = name.casefold()
                    if needle in folded:
                        total += 1
                        yield folded != needle, path, line, name, kind

        entries = [dict(name=name, kind=kind, line=line, path=path)
                   for _, path, line, name, kind in heapq.nsmallest(limit, matches())]
        return {**result, "symbols": entries, "total": total}
    forward, reverse, truncated = _graph(files, selected)
    result["graph_truncated"] = truncated
    if action == "dependencies":
        paths = selected or sorted(files)
        edge_limit = min(limit, 20)
        entries = [{"path": path, "imports": sorted(forward[path])[:edge_limit],
                    "dependents": sorted(reverse[path])[:edge_limit], "imports_total": len(forward[path]),
                    "dependents_total": len(reverse[path])} for path in paths[:limit]]
        return {**result, "dependencies": entries, "total": len(paths)}
    affected = _impact(selected, reverse)
    if action == "impact":
        rows = list(affected.values())
    else:
        rows = _tests(files, selected, affected)
    return {**result, action: rows[:limit], "total": len(rows)}


def run_cli(argv, *, cwd=None, cache_dir=None):
    parser = argparse.ArgumentParser(prog="ic repo", description="Inspect local source and select related tests")
    parser.add_argument("--cwd", type=Path, default=cwd or Path.cwd())
    parser.add_argument("--limit", type=int, default=50, help="maximum results, from 1 to 100")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="show index coverage and cache use")
    symbols = actions.add_parser("symbols", help="find indexed symbols by name")
    symbols.add_argument("query", nargs="?", default="")
    symbols.add_argument("--path", dest="paths", action="append", default=[])
    for action in ("dependencies", "impact", "tests"):
        sub = actions.add_parser(action)
        sub.add_argument("paths", nargs="*" if action == "dependencies" else "+")
    args = vars(parser.parse_args(argv))
    root = args.pop("cwd")
    try:
        print(json.dumps(query(root, cache_dir=cache_dir, **args), indent=2))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ic repo: {ascii(str(exc))}", file=sys.stderr)
        return 1
    return 0
