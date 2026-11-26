"""Run inside the disposable script container using only its mounted workspace."""

import base64
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import stat
import subprocess
import sys
import tempfile


MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_WORKSPACE_BYTES = 48 * 1024 * 1024
MAX_EXPORT_BYTES = 12 * 1024 * 1024
MAX_FILES = 128
MAX_CODE_BYTES = 32 * 1024
MAX_LOG_BYTES = 10 * 1024
SCRIPT_SECONDS = 12


def safe_filename(name):
    return (
        isinstance(name, str) and all(char.isprintable() for char in name)
        and 0 < len(name.encode("utf-8")) <= 240
        and not name.startswith(".") and "/" not in name and "\\" not in name
    )


def read_regular(path):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            if stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return source.read(MAX_FILE_BYTES + 1)
    except OSError:
        pass
    return None


def copy_workspace(source, working):
    originals = {}
    used = count = 0
    for subdir in ("inputs", "outputs"):
        target = working / subdir
        target.mkdir()
        for path in sorted((source / subdir).iterdir()):
            if not safe_filename(path.name) or path.is_symlink() or not path.is_file():
                continue
            size = path.stat().st_size
            count += 1
            used += size
            if count > MAX_FILES or size > MAX_FILE_BYTES or used > MAX_WORKSPACE_BYTES:
                raise ValueError("Workspace files exceed the script sandbox limits.")
            destination = target / path.name
            shutil.copyfile(path, destination)
            if subdir == "outputs":
                originals[path.name] = hashlib.sha256(destination.read_bytes()).digest()
    return originals


def run_script(language, code, working):
    executable = {"python": [sys.executable, "-c"], "shell": ["/bin/sh", "-c"]}.get(language)
    if executable is None or not isinstance(code, str) or not 0 < len(code.encode()) <= MAX_CODE_BYTES:
        raise ValueError("Provide a Python or shell script of at most 32 KiB.")
    if "\x00" in code:
        raise ValueError("Script contains an invalid character.")
    with tempfile.TemporaryFile(dir=working / ".tmp") as log:
        try:
            finished = subprocess.run(
                [*executable, code], cwd=working, timeout=SCRIPT_SECONDS,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            )
            code = finished.returncode
        except subprocess.TimeoutExpired:
            code = 124
        log.seek(0)
        output = log.read(MAX_LOG_BYTES + 1)
    text = output[:MAX_LOG_BYTES].decode(errors="replace")
    if len(output) > MAX_LOG_BYTES:
        text += "\n[Script output truncated.]"
    return code, text


def export_files(output_dir, originals):
    if output_dir.is_symlink() or not output_dir.is_dir():
        return [], []
    files = []
    skipped = []
    used = 0
    for path in sorted(output_dir.iterdir()):
        if not safe_filename(path.name):
            continue
        contents = read_regular(path)
        if contents is None or len(contents) > MAX_FILE_BYTES:
            skipped.append(path.name)
            continue
        if hashlib.sha256(contents).digest() == originals.get(path.name):
            continue
        if len(files) >= MAX_FILES or used + len(contents) > MAX_EXPORT_BYTES:
            skipped.append(path.name)
            continue
        used += len(contents)
        files.append({"name": path.name, "data": base64.b64encode(contents).decode("ascii")})
    return files, skipped[:32]


def main():
    try:
        request = json.loads(sys.stdin.buffer.readline(6 * MAX_CODE_BYTES + 4096))
        working = Path("/work")
        originals = copy_workspace(Path("/sources"), working)
        (working / ".tmp").mkdir()
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE_BYTES, MAX_FILE_BYTES))
        status, text = run_script(request["language"], request["code"], working)
        files, skipped = export_files(working / "outputs", originals)
        result = {"exit_code": status, "text": text, "files": files, "skipped": skipped}
    except ValueError as exc:
        result = {"error": str(exc)}
    except (OSError, KeyError, TypeError):
        result = {"error": "The script workspace could not be prepared or exported."}
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
