"""Operator-controlled Git diff, file approval, hunk staging and patch application."""
import argparse
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


_MAX_PATCH = 2 * 1024 * 1024
_DIFF_MODES = ("show", "stage", "apply")
_DIFF_OPTIONS = ("--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
                 "--submodule=short", "--ignore-submodules=none", "--src-prefix=a/", "--dst-prefix=b/")


class DiffError(Exception):
    """A Git diff or approval operation could not complete."""


def _git_command(*args):
    return ["git", "--no-pager", "--literal-pathspecs", "-c", "core.fsmonitor=false",
            "-c", "color.ui=false", "-c", "color.interactive=false", "-c", "apply.ignoreWhitespace=no",
            "-c", "diff.relative=false", *args]


def _git_env():
    env = os.environ.copy()
    env.pop("GIT_EXTERNAL_DIFF", None)
    env.pop("GIT_DIFF_OPTS", None)
    return env


def _capture(cwd, *args, data=None, limit=_MAX_PATCH, valid=(0,)):
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        process = subprocess.run(
            _git_command(*args), cwd=cwd, input=data, stdin=subprocess.DEVNULL if data is None else None,
            stdout=output, stderr=errors, timeout=30, env=_git_env(),
        )
        if process.returncode not in valid:
            errors.seek(0)
            detail = _safe_text(errors.read(2048)).strip()
            raise DiffError(detail or f"Git {args[0]} returned exit code {process.returncode}")
        output.seek(0)
        result = output.read(limit + 1)
    if len(result) > limit:
        raise DiffError(f"Git {args[0]} output exceeds {limit // 1024} KiB. Select fewer paths.")
    return result


def _safe_text(data):
    source = data.decode("utf-8", errors="backslashreplace")
    return "".join(char if char.isprintable() or char in "\n\t" else ascii(char)[1:-1] for char in source)


def _print_patch(patch):
    text = _safe_text(patch)
    if text:
        print(text, end="" if text.endswith("\n") else "\n", flush=True)


def _path_label(path):
    # Keep filenames on a single terminal line.
    return ascii(path)


def _path_list(data):
    return [os.fsdecode(item) for item in data.split(b"\x00") if item]


def _root(cwd):
    data = _capture(cwd, "rev-parse", "--show-toplevel", limit=16 * 1024)
    return Path(os.fsdecode(data.removesuffix(b"\n")))


def _untracked(cwd, paths):
    return _path_list(_capture(cwd, "ls-files", "--full-name", "--others", "--exclude-standard", "-z", "--", *paths))


def _show(cwd, paths, staged):
    options = ("--cached",) if staged else ()
    patch = _capture(cwd, "diff", *_DIFF_OPTIONS, *options, "--", *paths)
    _print_patch(patch)
    untracked = [] if staged else _untracked(cwd, paths)
    if untracked:
        print("Untracked files")
        for path in untracked:
            print(f"  {_path_label(path)}")
    if not patch and not untracked:
        print("No changes.")


def _terminal():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise DiffError("Interactive approval requires a terminal")


def _prompt(message):
    print(message, end=" ", flush=True)
    return sys.stdin.readline().strip().lower()


def _git_apply(root, patch, *options):
    _capture(root, "apply", "--whitespace=nowarn", *options, "-", data=patch)


def _require_writable_profile(root):
    from .policy import active_profile

    if active_profile(root).read_only:
        raise DiffError("The active environment profile makes this workspace read-only")


def _untracked_symlink_patch(root, path, binary_options):
    target = os.readlink(os.fsencode(root / path))
    with tempfile.TemporaryDirectory() as scratch:
        _capture(scratch, "init", "-q", "--template=")
        oid = _capture(scratch, "hash-object", "-w", "--stdin", data=target).decode("ascii").strip()
        _capture(scratch, "update-index", "--add", "--cacheinfo", "120000", oid, path)
        return _capture(scratch, "diff", "--cached", *binary_options)


def _stage(cwd, paths, hunks):
    root = _root(cwd)
    _require_writable_profile(root)
    _terminal()
    if hunks:
        result = subprocess.run(_git_command("-c", "interactive.diffFilter=", "add", "--patch", "--", *paths),
                                cwd=cwd, env=_git_env())
        return result.returncode
    tracked = _path_list(_capture(cwd, "diff", "--name-only", "-z", *_DIFF_OPTIONS, "--", *paths))
    new_files = _untracked(cwd, paths)
    if not tracked and not new_files:
        print("No changes to stage.")
        return 0
    binary_options = (*_DIFF_OPTIONS, "--binary", "--full-index", "--unified=3")
    candidates = dict.fromkeys(tracked + new_files)
    untracked = set(new_files)
    for path in candidates:
        if path in untracked:
            if path.endswith("/"):
                print(f"Skipping nested Git repository {_path_label(path)}.")
                continue
            try:
                mode = os.lstat(root / path).st_mode
            except OSError:
                continue
            if stat.S_ISDIR(mode):
                # A directory here is an untracked nested Git repository.
                print(f"Skipping nested Git repository {_path_label(path)}.")
                continue
            if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                print(f"Skipping special file {_path_label(path)}.")
                continue
            if stat.S_ISLNK(mode):
                try:
                    patch = _untracked_symlink_patch(root, path, binary_options)
                except OSError:
                    continue
            else:
                patch = _capture(root, "diff", "--no-index", *binary_options, "--", os.devnull, path, valid=(0, 1))
        else:
            patch = _capture(root, "diff", *binary_options, "--", path)
        if not patch:
            continue
        _print_patch(patch)
        choice = _prompt(f"Stage {_path_label(path)}? [y/N/q]")
        if choice in ("q", "quit"):
            break
        if choice in ("y", "yes"):
            _git_apply(root, patch, "--cached")
    return 0


def _read_patch(path):
    if path == "-":
        patch = sys.stdin.buffer.read(_MAX_PATCH + 1)
    else:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise DiffError("Patch input must be a regular file or stdin")
            patch = stream.read(_MAX_PATCH + 1)
    if not patch.strip():
        raise DiffError("Patch is empty")
    if len(patch) > _MAX_PATCH:
        raise DiffError("Patch exceeds 2 MiB")
    return patch


def _apply(cwd, path, *, index, check, yes):
    root = _root(cwd)
    if not check:
        _require_writable_profile(root)
    if not check and not yes:
        _terminal()
        if path == "-":
            raise DiffError("Use --yes to apply a patch from stdin")
    patch = _read_patch(path)
    options = ("--index",) if index else ()
    _print_patch(patch)
    _git_apply(root, patch, "--check", *options)
    if check:
        print("Patch applies cleanly.")
        return 0
    if not yes and _prompt(f"Apply patch in {_path_label(str(root))}? [y/N]") not in ("y", "yes"):
        print("Patch declined.")
        return 1
    _git_apply(root, patch, *options)
    print("Patch applied.")
    return 0


def _with_default_mode(argv):
    argv = list(argv)
    index = 0
    for _ in range(len(argv)):
        if index >= len(argv):
            break
        if argv[index] == "--cwd" and index + 1 < len(argv):
            index += 2
        elif argv[index].startswith("--cwd="):
            index += 1
        else:
            break
    if index == len(argv) or argv[index] not in (*_DIFF_MODES, "-h", "--help", "--cwd"):
        argv.insert(index, "show")
    return argv


def run_cli(argv, *, cwd=None):
    parser = argparse.ArgumentParser(prog="ic diff", description="Review changes and approve Git updates")
    parser.add_argument("--cwd", type=Path, default=cwd or Path.cwd())
    modes = parser.add_subparsers(dest="mode", required=True)
    show = modes.add_parser("show", help="show the working tree diff")
    show.add_argument("--staged", action="store_true", help="show changes staged in the Git index")
    show.add_argument("paths", nargs="*", metavar="PATH")
    stage = modes.add_parser("stage", help="preview and approve files or hunks to stage")
    stage.add_argument("--hunk", action="store_true", help="select hunks in Git's interactive staging menu")
    stage.add_argument("paths", nargs="*", metavar="PATH")
    apply = modes.add_parser("apply", help="preview, check and approve application of a patch")
    apply.add_argument("patch", metavar="PATCH", help="path from the current directory or - for stdin")
    apply.add_argument("--index", action="store_true", help="apply to the working tree and the index")
    confirmation = apply.add_mutually_exclusive_group()
    confirmation.add_argument("--check", action="store_true", help="preview and check patch applicability")
    confirmation.add_argument("--yes", action="store_true", help="approve patch application without a prompt")
    args = parser.parse_args(_with_default_mode(argv))
    try:
        root = Path(args.cwd).expanduser().resolve(strict=True)
        if args.mode == "show":
            _show(root, args.paths, args.staged)
            return 0
        if args.mode == "stage":
            return _stage(root, args.paths, args.hunk)
        return _apply(root, args.patch, index=args.index, check=args.check, yes=args.yes)
    except KeyboardInterrupt:
        return 130
    except (DiffError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        detail = _safe_text(str(exc).encode("utf-8", "backslashreplace"))
        print(f"ic diff: {detail}", file=sys.stderr)
        return 1
