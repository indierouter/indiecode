"""Private Git storage for team worktrees and patch assembly."""
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

PATCH_LIMIT = 32 * 1024 * 1024


class TeamGitError(RuntimeError):
    pass


class PatchConflict(TeamGitError):
    pass


def git_environment():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0")
    return env


def _git(cwd, *args, data=None, output_limit=1024 * 1024):
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        input_options = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", *args],
            cwd=cwd, env=git_environment(), stdout=output, stderr=errors, timeout=90, **input_options)
        if result.returncode:
            errors.seek(0)
            detail = errors.read(4096).decode("utf-8", "replace").strip()
            if not detail:
                output.seek(0)
                detail = output.read(4096).decode("utf-8", "replace").strip()
            raise TeamGitError(detail or f"git {args[0]} exited {result.returncode}")
        if output.tell() > output_limit:
            raise TeamGitError(f"git {args[0]} output exceeded {output_limit} bytes")
        output.seek(0)
        return output.read()


def identify_repo(cwd):
    root = Path(os.fsdecode(_git(cwd, "rev-parse", "--show-toplevel").rstrip(b"\r\n"))).resolve()
    base = _git(root, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    return root, base


def save_patch(path, patch):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(patch)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class TeamGit:
    def __init__(self, directory, base):
        self.directory = directory
        self.repo = directory / "repository.git"
        self.base = base

    def initialize(self, source):
        _git(self.directory, "init", "--bare", "--template=", str(self.repo))
        _git(self.repo, "fetch", "--no-tags", "--no-write-fetch-head", "--no-auto-gc",
             "--", str(source), self.base)
        _git(self.repo, "update-ref", "refs/indiecode/base", self.base)

    def create_worktree(self, path):
        try:
            _git(self.repo, "worktree", "add", "--detach", str(path), self.base)
        except TeamGitError:
            self.remove_worktree(path)
            raise

    def prune_worktrees(self):
        if self.repo.is_dir():
            _git(self.repo, "worktree", "prune")

    def remove_worktree(self, path):
        path = Path(path)
        if not path.exists() and not path.is_symlink():
            return
        if path.is_dir() and not path.is_symlink():
            try:
                _git(self.repo, "worktree", "remove", "--force", str(path))
                return
            except TeamGitError:
                pass
            shutil.rmtree(path, ignore_errors=False)
        else:
            path.unlink()
        self.prune_worktrees()

    def apply(self, path, patches):
        for source in patches:
            patch = source.read_bytes()
            if not patch:
                continue
            try:
                _git(path, "apply", "--index", "--3way", "--whitespace=nowarn", "-", data=patch)
            except TeamGitError as exc:
                raise PatchConflict(f"could not apply {source.name}: {exc}") from None

    def tree(self, path):
        return _git(path, "write-tree").decode("ascii").strip()

    def patch(self, path, baseline):
        _git(path, "add", "-A", "--", ".")
        return _git(path, "diff", "--cached", "--binary", "--full-index", "--no-renames",
                    "--no-ext-diff", "--no-textconv", "--no-color", baseline, "--",
                    output_limit=PATCH_LIMIT)

    def check(self, path):
        _git(path, "diff", "--cached", "--check", self.base, "--")

    def review_excerpt(self, path):
        command = ["git", "diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-color", self.base, "--"]
        with tempfile.TemporaryFile() as stream:
            subprocess.run(command, cwd=path, env=git_environment(), stdin=subprocess.DEVNULL,
                           stdout=stream, stderr=subprocess.DEVNULL, timeout=90, check=True)
            stream.seek(0)
            excerpt = stream.read(16385)
        suffix = "\n[Patch excerpt truncated. Inspect the affected files.]" if len(excerpt) > 16384 else ""
        return excerpt[:16384].decode("utf-8", "replace") + suffix
