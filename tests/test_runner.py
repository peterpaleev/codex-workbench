from pathlib import Path
import socket
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

from workbench import runner as implementation
from workbench import sandbox
from workbench.sandbox import SandboxError, _sanitize_result


FAKE_CODEX = '''
import json, os, sys

resuming = False

def emit(message):
    print(json.dumps(message), flush=True)

def notify(method, **params):
    emit({"method": method, "params": params})

def metered(total, last, turn_id):
    keys = ["inputTokens", "outputTokens", "cachedInputTokens"]
    notify("thread/tokenUsage/updated", threadId="thread-fixture", turnId=turn_id,
           tokenUsage={"total": dict(zip(keys, total)), "last": dict(zip(keys, last))})

def model(name, label=None):
    return {"model": name, "displayName": label or name, "defaultReasoningEffort": "medium",
            "supportedReasoningEfforts": [{"reasoningEffort": "medium"}, {"reasoningEffort": "high"}]}

assert os.path.basename(os.getcwd()) == "execution"
assert "OPENAI_API_KEY" not in os.environ
assert sys.argv[sys.argv.index("--enable") + 1] == "code_mode_host"
assert "code_mode_host" not in [sys.argv[i+1] for i, arg in enumerate(sys.argv) if arg == "--disable"]
for line in sys.stdin:
    request = json.loads(line)
    params = request.get("params", {})
    method = request.get("method")
    request_id = request.get("id")
    if method == "initialized":
        continue
    if method == "initialize":
        assert params["capabilities"]["experimentalApi"]
        result = {}
    elif method == "account/login/start":
        assert params == {"type": "apiKey", "apiKey": "fixture-only-key"}
        result = {"type": "apiKey"}
    elif method == "model/list":
        if not params["cursor"]:
            result = {"data": [model("gpt-6.2-astra"), model("gpt-6.2-sol"), model("project-denied")],
                      "nextCursor": "more"}
        else:
            result = {"data": [model("gpt-6-sol"), model("gpt-extra", "Extra Astra")], "nextCursor": None}
    elif method in {"thread/start", "thread/resume"}:
        assert params["approvalPolicy"] == "never" and params["permissions"] == "workbench-closed"
        resuming = method == "thread/resume"
        if resuming:
            assert params["excludeTurns"] and params["threadId"] == "thread-fixture"
        else:
            assert params["dynamicTools"][0]["name"] == "run_workspace_script"
            assert params["historyMode"] == "paginated"
        result = {"thread": {"id": "thread-fixture"}}
    elif method == "turn/start":
        assert params["model"] == "gpt-6.2-sol" and params["effort"] == "high"
        assert params["permissions"] == "workbench-closed"
        emit({"id": request_id, "result": {"turn": {"id": "turn-now"}}})
        if resuming:
            metered((60, 30, 14), (10, 5, 4), "turn-before")
            metered((60, 30, 14), (10, 5, 4), "turn-now")
            metered((72, 38, 16), (12, 8, 2), "turn-now")
            metered((77, 42, 17), (5, 4, 1), "turn-now")
        else:
            metered((12, 8, 2), (12, 8, 2), "turn-now")
            metered((17, 12, 3), (5, 4, 1), "turn-now")
            metered((17, 12, 3), (5, 4, 1), "turn-now")
        emit({"id": "tool-call", "method": "item/tool/call", "params": {
              "threadId": "thread-fixture", "turnId": "turn-now", "tool": "run_workspace_script",
              "arguments": {"language": "python", "code": "print(7)"}}})
        continue
    elif request_id == "tool-call":
        assert request["result"]["success"] and "Saved files: report.csv" in str(request["result"])
        notify("item/completed", threadId="thread-fixture", turnId="turn-now",
               item={"type": "agentMessage", "text": "Report ready.", "phase": "final_answer"})
        notify("turn/completed", threadId="thread-fixture", turn={"id": "turn-now", "status": "completed"})
        continue
    else:
        raise RuntimeError(method)
    emit({"id": request_id, "result": result})
'''


@pytest.fixture
def runner(tmp_path, monkeypatch):
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(f"#!{sys.executable}\n{FAKE_CODEX}")
    fake_codex.chmod(0o700)
    key_file = tmp_path / "key"
    key_file.write_text("fixture-only-key\n")
    settings = SimpleNamespace(
        codex_binary=str(fake_codex), codex_home=tmp_path / "codex",
        codex_api_key_file=key_file, task_timeout_seconds=6, enable_web_search=True,
        model_allowlist=("project-denied", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-sol", "gpt-extra"),
        script_runtime="docker", script_image="unused",
    )
    monkeypatch.setattr(implementation, "_project_models", lambda *_: {
        "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-sol", "gpt-extra",
    })
    return implementation.Runner(settings)


def test_catalog_intersects_project_and_filters_astra(runner):
    assert runner.models() == [
        {"id": "gpt-6.2-sol", "label": "gpt-6.2-sol", "efforts": ["medium", "high"], "default_effort": "medium"},
        {"id": "gpt-6-sol", "label": "gpt-6-sol", "efforts": ["medium", "high"], "default_effort": "medium"},
    ]


@pytest.mark.parametrize("thread", [None, "thread-fixture"])
def test_routing_continuation_and_exact_per_turn_usage(runner, tmp_path, monkeypatch, thread):
    calls = []

    def fake_sandbox(workspace, arguments, deadline):
        calls.append((workspace, arguments))
        return 0, "7\n", ["report.csv"], []

    monkeypatch.setattr(runner.sandbox, "run", fake_sandbox)
    progress = []
    workspace = tmp_path / "dedicated-workspace"
    result = runner.run(prompt="Make a CSV", workspace=workspace, model="gpt-6.2-sol", effort="high",
                        thread_id=thread, progress=progress.append)
    assert result == implementation.RunResult("Report ready.", "thread-fixture", 17, 12, 3)
    assert calls == [(workspace, {"language": "python", "code": "print(7)"})]
    assert progress == ["Codex is working", "Running a script in the isolated workspace"]


def test_rejects_forged_model_or_effort(runner, tmp_path):
    for model, effort in [("gpt-6.2-astra", "high"), ("project-denied", "high"), ("gpt-6.2-sol", "max")]:
        with pytest.raises(implementation.RunnerError):
            runner.run(prompt="Hello", workspace=tmp_path, model=model, effort=effort)


@pytest.mark.parametrize("name", ["../secret", "/outside", ".hidden", "nested/file", "nested\\file", "\x00file"])
def test_rejects_unsafe_exports(name):
    with pytest.raises(SandboxError, match="invalid file"):
        _sanitize_result({"files": [{"name": name, "data": "YQ=="}], "text": "", "exit_code": 0})


@pytest.mark.parametrize("host", ["tcp://127.0.0.1:2375", "unix://foreign/data.sock", "unix:////edge", "unix:///data.sock\n"])
def test_docker_rejects_nonlocal_or_malformed_socket(monkeypatch, host):
    monkeypatch.setenv("DOCKER_HOST", host)
    with pytest.raises(SandboxError, match="local Unix socket"):
        sandbox.ScriptSandbox("/usr/bin/docker", "python")._environment()


def test_rootless_docker_checks_socket_daemon_and_limits(tmp_path, monkeypatch):
    client = sandbox.ScriptSandbox("/usr/bin/docker", "python")
    with tempfile.TemporaryDirectory(prefix="cw-", dir="/tmp") as directory, socket.socket(
        socket.AF_UNIX, socket.SOCK_STREAM
    ) as listener:
        socket_path = Path(directory) / "docker.sock"
        listener.bind(str(socket_path))
        monkeypatch.setattr(sandbox.os, "getuid", lambda: socket_path.stat().st_uid or 65534)
        if not socket_path.stat().st_uid:
            pytest.skip("Fixture needs a non-root user-owned Unix socket")
        monkeypatch.setenv("DOCKER_HOST", f"unix://{socket_path}")
        environment = client._environment()
        assert environment["DOCKER_HOST"] == f"unix://{socket_path}"
        info = SimpleNamespace(
            returncode=0,
            stdout=b'{"security":["name=rootless"],"cgroup":"2", "driver":"systemd","limits":[true,true,true,true]}',
        )
        monkeypatch.setattr(sandbox.subprocess, "run", lambda *_, **__: info)
        assert client._container_identity(environment, time.monotonic() + 3) == (0, 0)
        command = client._command(Path(tmp_path), 0, 0)
        assert {"--user=0:0", "--cap-drop=ALL", "--security-opt=no-new-privileges"} <= set(command)
        info.stdout = info.stdout.replace(b"systemd", b"none")
        with pytest.raises(SandboxError, match="cgroup v2"):
            client._container_identity(environment, time.monotonic() + 3)
