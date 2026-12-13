"""Server-owned Docker worker policy and lifecycle."""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from . import provider_relay


WORKSPACE = PurePosixPath("/work")
WORKER_HOME = "/state"
_CONTROL_TIMEOUT = 8
_SESSION_BYTES = 32 * 1024 * 1024
_SESSION_STEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_DOCKER_ENV = {"PATH": os.defpath}
_BOOTSTRAP = """
import json, os, sys
sys.path.insert(0, '/opt/indiecode')
environment, provider, *extra = json.loads(sys.stdin.readline())
os.environ.update(environment)
if os.getcwd() != os.environ['INDIECODE_CWD']:
    sys.exit('the Docker workspace directory changed before startup')
os.makedirs(os.environ['HOME'], mode=0o700, exist_ok=True)
fd = os.open('/state/providers.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, 'w') as config:
    json.dump({'env': provider}, config)
from indiecode import main, STATE
if extra:
    from indiecode.docker_extensions import install_extensions
    install_extensions(extra[0])
    STATE.STRICT_EXTENSIONS = True
main()
"""


class SandboxError(RuntimeError):
    """The configured sandbox could not fulfill its contract."""


def _setting(name, default):
    return os.environ.get(f"INDIECODE_SERVER_SANDBOX_{name}", default)


def _limit(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(_setting(name, str(default)))
        if minimum <= value <= maximum:
            return value
    except ValueError:
        pass
    raise SandboxError(f"INDIECODE_SERVER_SANDBOX_{name} must be between {minimum} and {maximum}")


def _docker(command: list[str], operation: str, *, missing_ok: bool = False) -> str:
    try:
        result = subprocess.run(command, env=_DOCKER_ENV, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, errors="replace", timeout=_CONTROL_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        raise SandboxError(f"could not {operation} using the local Docker Engine") from None
    removing = "No such container:" in result.stderr or "removal of container" in result.stderr
    if result.returncode and not (missing_ok and removing):
        detail = result.stderr.strip().splitlines()
        raise SandboxError(f"could not {operation}: {detail[-1][:500]}" if detail else f"could not {operation}")
    return result.stdout.strip()


def _bind(source: Path, destination: str, read_only: bool = False) -> str:
    if "," in str(source) or any(char in str(source) for char in '\r\n"'):
        raise SandboxError("Docker bind source path contains an unsupported character")
    return (f"type=bind,src={source},dst={destination},bind-recursive=disabled"
            + (",readonly" if read_only else ""))


@dataclass(frozen=True)
class DockerSandbox:
    command: tuple[str, ...]
    image: str
    network: str
    workspace: Path
    state: Path
    memory_mib: int
    cpu_millicores: int
    pids: int
    uid: int
    gid: int
    extensions: dict[str, str] = field(default_factory=dict, repr=False)
    checkpoints: bool = True
    session_directory: Path | None = None

    @property
    def sessions(self) -> Path:
        return self.session_directory or self.state / "sessions"

    def scoped(self, workspace: Path, namespace: str):
        """Mount only this principal's workspace and use separate session storage."""
        _bind(workspace, str(WORKSPACE))
        if not workspace.is_relative_to(self.workspace):
            raise SandboxError("access workspace is outside the server workspace")
        directory = self.state / "access-sessions"
        sessions = directory / namespace
        for path in (directory, sessions):
            path.mkdir(mode=0o700, exist_ok=True)
            _require_private_directory(path)
        return replace(self, workspace=workspace, session_directory=sessions, network="none", extensions={})

    def workdir(self, cwd: str) -> str:
        return str(WORKSPACE / Path(cwd).relative_to(self.workspace).as_posix())

    def worker(self, cwd: str, mode: str, session_id: str | None, timeout: int):
        return DockerWorker(self, cwd, mode, session_id, timeout)


def _require_private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise SandboxError("Docker sandbox state and sessions must be private server-owned directories")


def load_sandbox(workspace: Path, home: Path, api_key_file: Path | None, *, mode=None) -> DockerSandbox | None:
    from .state import STATE
    if mode is None:
        mode = os.environ.get("INDIECODE_SERVER_SANDBOX", "docker").strip()
    if mode == "process":
        return None
    if mode != "docker":
        raise SandboxError("INDIECODE_SERVER_SANDBOX must be process or docker")
    if sys.platform != "linux" or not (executable := shutil.which("docker")):
        raise SandboxError("Docker workers require Linux and the Docker CLI. "
                           "Use --sandbox process only for trusted workloads.")
    if api_key_file and api_key_file.resolve().is_relative_to(workspace):
        raise SandboxError("the server API key file must be outside the Docker workspace")
    if home.resolve().is_relative_to(workspace):
        raise SandboxError("the server indiecode home must be outside the Docker workspace")
    if Path("/var/run/docker.sock").resolve().is_relative_to(workspace):
        raise SandboxError("the Docker workspace must not contain the Docker socket")

    memory = _limit("MEMORY_MIB", 512, 64, 65536)
    cpu = _limit("CPU_MILLICORES", 1000, 100, 32000)
    pids = _limit("PIDS", 128, 16, 4096)
    state = Path(_setting("STATE_DIR", str(home / "docker-sandbox"))).expanduser().resolve()
    if workspace.is_relative_to(state) or state.is_relative_to(workspace):
        raise SandboxError("the Docker workspace and sandbox state directory must be separate")
    # Use the local socket directly without loading Docker contexts or client proxy configuration.
    command = (str(Path(executable).resolve()), "--config", "/proc/self/fd", "--host", "unix:///var/run/docker.sock")
    info = _docker([*command, "info", "--format", "{{json .}}"], "inspect Docker Engine")
    try:
        details = json.loads(info)
        supported = (details["OSType"] == "linux"
                     and all(details[key] for key in ("MemoryLimit", "SwapLimit", "CpuCfsQuota", "PidsLimit"))
                     and any(opt.startswith("name=seccomp") and "unconfined" not in opt
                             for opt in details["SecurityOptions"]))
    except (KeyError, TypeError, ValueError):
        supported = False
    if not supported:
        raise SandboxError("Docker Engine must support Linux memory, swap, CPU and PID limits and seccomp")

    image_name = _setting("IMAGE", "indiecode:9.0").strip()
    image_info = _docker([*command, "image", "inspect", "--format", "{{json .}}",
                          "--", image_name], "inspect the local worker image")
    try:
        image_details = json.loads(image_info)
        image_id = image_details["Id"]
        volumes = image_details["Config"].get("Volumes")
    except (KeyError, TypeError, ValueError):
        raise SandboxError("Docker did not return the expected worker image metadata") from None
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id) or volumes:
        raise SandboxError("the local worker image must have an immutable ID and no declared volumes")

    network = _setting("NETWORK", "none").strip()
    if network != "none":
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", network):
            raise SandboxError("the Docker network must be none or a Docker bridge name")
        network_info = _docker([*command, "network", "inspect", "--format", "{{.Id}} {{.Driver}}",
                                "--", network], "inspect the Docker network")
        network, _, driver = network_info.partition(" ")
        if driver != "bridge" or not re.fullmatch(r"[a-f0-9]{64}", network):
            raise SandboxError("Docker workers can only use a Docker bridge network")

    _bind(workspace, str(WORKSPACE))
    _bind(state, WORKER_HOME)
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    sessions = state / "sessions"
    sessions.mkdir(mode=0o700, exist_ok=True)
    for path in (state, sessions):
        _require_private_directory(path)
    uid, gid = (os.geteuid(), os.getegid()) if os.geteuid() else (1000, 1000)
    extensions = {}
    source_setting = _setting("EXTENSIONS_DIR", "").strip()
    if not STATE.NO_EXTENSIONS and source_setting:
        from .docker_extensions import load_extensions
        try:
            source = Path(source_setting).expanduser().resolve()
        except RuntimeError as exc:
            raise SandboxError("could not resolve Docker extension directory") from exc
        if api_key_file and api_key_file.resolve().is_relative_to(source):
            raise SandboxError("the extension directory must not contain the server key file")
        extensions = load_extensions(workspace, home)
    return DockerSandbox(command, image_id, network, workspace, state, memory, cpu, pids, uid, gid,
                         extensions, STATE.CHECKPOINTS_ENABLED)


class DockerWorker:
    """One Docker container and its private staging directory."""

    def __init__(self, sandbox: DockerSandbox, cwd: str, mode: str,
                 session_id: str | None, timeout: int):
        self.sandbox = sandbox
        self.name = f"indiecode-worker-{uuid.uuid4().hex}"
        self.cwd = cwd
        self.mode = mode
        self.session_id = session_id
        self.timeout = timeout
        self.staging = tempfile.TemporaryDirectory(prefix="worker-", dir=sandbox.state)
        self.files = Path(self.staging.name)
        self.attempted_create = False
        self.removal_error = None
        self.removal_attempted = False
        self.relay = None

    def route_provider(self, provider):
        if self.sandbox.network == "none":
            self.relay = provider_relay.ProviderRelay(provider, self.timeout, self.sandbox.uid)
            provider.update(base_url=provider_relay.BASE_URL, api_key="")

    def _create_command(self, *, script=None) -> list[str]:
        policy = self.sandbox
        maintenance = script is not None
        mounts, args = [], []
        if not maintenance:
            mounts += ["--mount", _bind(self.files, f"{WORKER_HOME}/sessions")]
            if self.relay is not None:
                mounts += ["--mount", _bind(self.relay.path, provider_relay.SOCKET_PATH, read_only=True)]
            args.append("--worker")
            if not policy.extensions:
                args.append("--no-extensions")
            if not policy.checkpoints:
                args.append("--no-checkpoint")
        return [*policy.command, "container", "create", "--name", self.name, "--rm", "--interactive",
                "--label", "io.indiecode.worker=true", "--no-healthcheck", "--pull", "never",
                "--user", f"{policy.uid}:{policy.gid}", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges=true", "--read-only", "--ipc", "private",
                "--cgroupns", "private", "--network", "none" if maintenance else policy.network, "--log-driver", "none",
                "--cpus", f"{policy.cpu_millicores / 1000:.3f}", "--pids-limit", str(policy.pids),
                "--memory", f"{policy.memory_mib}m", "--memory-swap", f"{policy.memory_mib}m",
                "--ulimit", "core=0", "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m,mode=1777",
                "--tmpfs", f"/state:rw,nosuid,nodev,size=32m,mode=0700,uid={policy.uid},gid={policy.gid}",
                "--mount", _bind(policy.workspace, str(WORKSPACE), read_only=self.mode == "plan"),
                *mounts,
                "--workdir", policy.workdir(self.cwd), "--entrypoint", "/usr/bin/tini", policy.image,
                "--", "/usr/bin/timeout", "--kill-after=2s", f"{self.timeout + 2}s",
                "/usr/local/bin/python3", "-I", "-c", script if maintenance else _BOOTSTRAP, *args]

    def start(self, *, script=None) -> subprocess.Popen:
        policy = self.sandbox
        if policy.workspace.resolve(strict=True) != policy.workspace:
            raise SandboxError("the Docker workspace mount changed before startup")
        if self.session_id:
            filename = f"{self.session_id}.jsonl"
            shutil.copyfile(policy.sessions / filename, self.files / filename)
            (self.files / filename).chmod(0o600)
        if os.geteuid() == 0:
            os.chown(self.files, policy.uid, policy.gid)
            if self.session_id:
                os.chown(self.files / filename, policy.uid, policy.gid)
        self.attempted_create = True
        _docker(self._create_command(script=script), "create a Docker worker")
        return subprocess.Popen(
            [*policy.command, "container", "start", "--attach", "--interactive", self.name],
            env=_DOCKER_ENV, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", start_new_session=True,
        )

    def remove(self):
        if self.attempted_create and not self.removal_attempted:
            self.removal_attempted = True
            try:
                _docker([*self.sandbox.command, "container", "rm", "--force", self.name],
                        "remove the Docker worker", missing_ok=True)
            except SandboxError as error:
                self.removal_error = str(error)

    def save_session(self, session_id: str | None):
        if not isinstance(session_id, str) or not _SESSION_STEM.fullmatch(session_id):
            return
        if self.session_id and session_id != self.session_id:
            raise SandboxError("Docker worker returned a different session ID")
        source = self.files / f"{session_id}.jsonl"
        destination = self.sandbox.sessions / source.name
        try:
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > _SESSION_BYTES:
                    raise SandboxError("invalid or oversized Docker worker session")
                saved = tempfile.NamedTemporaryFile(dir=destination.parent, delete=False)
                try:
                    with saved:
                        shutil.copyfileobj(stream, saved)
                        saved.flush()
                        os.fsync(saved.fileno())
                    if self.session_id:
                        os.replace(saved.name, destination)
                    else:
                        os.link(saved.name, destination)
                finally:
                    Path(saved.name).unlink(missing_ok=True)
        except OSError as error:
            raise SandboxError(f"could not persist the Docker worker session: {error.strerror}") from None

    def close(self):
        self.remove()
        if self.relay is not None:
            self.relay.close()
            self.relay = None
        try:
            self.staging.cleanup()
        except OSError as error:
            print(f"indiecode: could not remove Docker worker staging at {self.files}: {error.strerror}",
                  file=sys.stderr)
