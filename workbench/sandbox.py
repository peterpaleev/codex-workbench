"""Run scripts with an allowlisted container command and bounded file export."""

import base64
import json
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import tempfile
import time
import uuid

from .sandbox_guest import MAX_CODE_BYTES, MAX_EXPORT_BYTES, MAX_FILE_BYTES, MAX_FILES, safe_filename


MAX_TOOL_TEXT = 12 * 1024
MAX_CONTAINER_REPLY = 4 * MAX_EXPORT_BYTES // 3 + 512 * 1024
GUEST_PROGRAM = Path(__file__).with_name("sandbox_guest.py").resolve()

SCRIPT_TOOL = {
    "type": "function",
    "name": "run_workspace_script",
    "description": (
        "Execute Python 3 or POSIX shell in an isolated workspace with no network. "
        "The working directory contains inputs/ for attachments and outputs/ for generated files. "
        "Save downloadable files directly in outputs/ using ordinary non-hidden filenames. "
        "Files saved in outputs/ are available to later calls. The tool returns the script output and saved filenames."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {"language": {"enum": ["python", "shell"]}, "code": {"type": "string"}},
        "required": ["language", "code"],
        "additionalProperties": False,
    },
}


class SandboxError(RuntimeError):
    pass


def _bounded_stdout(process, limit, deadline):
    output = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise SandboxError("The script container timed out.")
            data = os.read(process.stdout.fileno(), 65536)
            if not data:
                break
            output.extend(data)
            if len(output) > limit:
                raise SandboxError("The script container exceeded its output limit.")
    if process.wait(timeout=max(0, deadline - time.monotonic())):
        raise SandboxError("The script container could not complete.")
    return json.loads(output)


def _sanitize_result(result):
    if not isinstance(result, dict):
        raise SandboxError("The script container returned an invalid response.")
    if isinstance(result.get("error"), str):
        raise SandboxError(result["error"][:180])
    raw_files = result.get("files")
    text = result.get("text")
    status = result.get("exit_code")
    raw_skipped = result.get("skipped", [])
    if (
        not isinstance(raw_files, list) or len(raw_files) > MAX_FILES
        or not isinstance(text, str) or type(status) is not int
        or not isinstance(raw_skipped, list)
    ):
        raise SandboxError("The script container returned an invalid response.")

    total = 0
    files = {}
    for item in raw_files:
        if not isinstance(item, dict) or not safe_filename(item.get("name")) or not isinstance(item.get("data"), str):
            raise SandboxError("The script container returned an invalid file.")
        name = item["name"]
        contents = base64.b64decode(item["data"], validate=True)
        total += len(contents)
        if name in files or len(contents) > MAX_FILE_BYTES or total > MAX_EXPORT_BYTES:
            raise SandboxError("Generated files exceeded the script export limits.")
        files[name] = contents
    skipped = [name for name in raw_skipped[:32] if safe_filename(name)]
    return status, text[:MAX_TOOL_TEXT], files, skipped


def _save_outputs(output_dir, files):
    for name, contents in files.items():
        pending = None
        try:
            with tempfile.NamedTemporaryFile(dir=output_dir, prefix=".", delete=False) as stream:
                pending = Path(stream.name)
                stream.write(contents)
            pending.replace(output_dir / name)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)


class ScriptSandbox:
    def __init__(self, runtime, image):
        self.runtime = runtime
        self.image = image

    def _command(self, workspace, uid, group):
        if any(char in str(path) for path in (workspace, GUEST_PROGRAM) for char in (",", "\n")):
            raise SandboxError("The script workspace has an invalid path.")
        command = [self.runtime, "run", "--rm", "--interactive", "--pull=never"]
        if Path(self.runtime).name == "podman":
            command.extend(["--userns=keep-id", "--http-proxy=false"])
        return command + [
            "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--read-only",
            f"--user={uid}:{group}", "--memory=128m", "--memory-swap=128m", "--cpus=0.5",
            "--pids-limit=32", "--ulimit=nofile=128:128", "--ulimit=core=0:0", "--log-driver=none",
            f"--tmpfs=/work:rw,nosuid,nodev,noexec,size=64m,nr_inodes=512,mode=0700,uid={uid},gid={group}",
            "--env=HOME=/work", "--env=TMPDIR=/work/.tmp", "--env=PYTHONDONTWRITEBYTECODE=1",
            f"--mount=type=bind,source={workspace},destination=/sources,readonly",
            f"--mount=type=bind,source={GUEST_PROGRAM},destination=/sandbox_guest.py,readonly",
            "--entrypoint=python",
        ]

    def _environment(self):
        environment = {"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8"}
        for key in ("HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
            if value := os.environ.get(key):
                environment[key] = value
        docker_socket = os.environ.get("DOCKER_HOST", "")
        if Path(self.runtime).name == "docker" and docker_socket:
            if (not docker_socket.startswith("unix:///") or docker_socket.startswith("unix:////")
                    or any(char.isspace() or not char.isprintable() or char in "?#" for char in docker_socket)):
                raise SandboxError("DOCKER_HOST must be an absolute local Unix socket URL.")
            environment["DOCKER_HOST"] = docker_socket
        return environment

    def _container_identity(self, environment, deadline):
        uid, group = os.getuid(), os.getgid()
        if not uid:
            raise SandboxError("The script worker must run as a dedicated non-root account.")
        if "DOCKER_HOST" not in environment:
            return uid, group

        socket_info = Path(environment["DOCKER_HOST"].removeprefix("unix://")).stat()
        if not stat.S_ISSOCK(socket_info.st_mode) or socket_info.st_uid != uid:
            raise SandboxError("Use a rootless Docker socket owned by the script worker account.")
        template = (
            '{"security":{{json .SecurityOptions}},"cgroup":{{json .CgroupVersion}},'
            '"driver":{{json .CgroupDriver}},"limits":[{{json .CPUCfsQuota}},'
            '{{json .MemoryLimit}},{{json .SwapLimit}},{{json .PidsLimit}}]}'
        )
        info = subprocess.run(
            [self.runtime, "info", "--format", template], env=environment, cwd="/",
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
            timeout=max(0, min(3, deadline - time.monotonic())),
        )
        if info.returncode:
            raise SandboxError("The rootless Docker daemon is unavailable.")
        data = json.loads(info.stdout)
        rootless = any(option.split(",", 1)[0] == "name=rootless" for option in data.get("security") or [])
        if (not rootless or data.get("cgroup") != "2" or data.get("driver") != "systemd"
                or data.get("limits") != [True, True, True, True]):
            raise SandboxError("Rootless Docker needs cgroup v2, systemd and CPU, memory, swap and PID limits.")
        # A rootless daemon maps container UID/GID zero to the non-root host account.
        # This lets the container read the worker's 0700 input directory, with all capabilities dropped.
        return 0, 0

    def _run_container(self, workspace, request, deadline):
        environment = self._environment()
        with tempfile.TemporaryDirectory(prefix="workbench-runtime-") as runtime_config, tempfile.TemporaryFile() as payload:
            if Path(self.runtime).name == "docker":
                # Docker's user config may automatically insert its proxies into each container.
                environment["DOCKER_CONFIG"] = runtime_config
            command = self._command(workspace, *self._container_identity(environment, deadline))
            name = f"workbench-script-{uuid.uuid4().hex}"
            command.extend([f"--name={name}", self.image, "-I", "-B", "/sandbox_guest.py"])
            payload.write(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
            payload.seek(0)
            with subprocess.Popen(
                command, stdin=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=environment, cwd="/", start_new_session=True,
            ) as process:
                try:
                    return _bounded_stdout(process, MAX_CONTAINER_REPLY, deadline)
                except BaseException:
                    if process.poll() is None:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    try:
                        subprocess.run(
                            [self.runtime, "rm", "-f", name], timeout=3, env=environment, cwd="/",
                            check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        )
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                    raise

    def run(self, workspace, arguments, deadline):
        if not self.runtime:
            raise SandboxError("Script execution is disabled on this deployment.")
        if not isinstance(arguments, dict) or set(arguments) != {"language", "code"}:
            raise SandboxError("Provide a Python or shell script.")
        language, code = arguments["language"], arguments["code"]
        if not isinstance(language, str) or language not in {"python", "shell"} or not isinstance(code, str):
            raise SandboxError("Provide a Python or shell script.")
        try:
            if "\x00" in code or not 0 < len(code.encode("utf-8")) <= MAX_CODE_BYTES:
                raise SandboxError("Provide a script of at most 32 KiB with no null characters.")
            workspace = Path(workspace).resolve(strict=True)
            deadline = min(deadline, time.monotonic() + 25)
            if deadline - time.monotonic() < 2:
                raise SandboxError("There is insufficient time left to start a script.")
            result = self._run_container(workspace, arguments, deadline)
            status, text, files, skipped = _sanitize_result(result)
            _save_outputs(workspace / "outputs", files)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise SandboxError("The isolated script runtime is unavailable or returned invalid data.") from exc
        return status, text, list(files), skipped
