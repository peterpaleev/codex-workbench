from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
import os


MIB = 1024 * 1024


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    workspace_dir: Path
    public_origin: str
    auth_mode: str
    title: str
    account_url: str
    codex_binary: str
    codex_home: Path
    codex_api_key_file: Path | None
    script_runtime: str
    script_image: str
    model_allowlist: tuple[str, ...]
    enable_web_search: bool
    task_timeout_seconds: int
    max_file_bytes: int
    max_owner_bytes: int
    max_total_bytes: int
    max_jobs_per_hour: int
    max_queue_depth: int
    daily_tokens: int
    min_free_bytes: int

    @classmethod
    def from_env(cls, environ=None):
        env = os.environ if environ is None else environ
        data = Path(env.get("WORKBENCH_DATA_DIR", ".state")).resolve()
        origin = env.get("WORKBENCH_PUBLIC_ORIGIN", "http://localhost:18893").rstrip("/")
        parsed = urlsplit(origin)
        loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback)
                or not parsed.hostname or parsed.path or parsed.query
                or parsed.fragment or parsed.username or parsed.password):
            raise ValueError("WORKBENCH_PUBLIC_ORIGIN must be an HTTPS origin or a loopback HTTP origin")
        auth_mode = env.get("WORKBENCH_AUTH_MODE", "disabled")
        if auth_mode not in {"disabled", "local", "telegram"}:
            raise ValueError("Invalid WORKBENCH_AUTH_MODE")
        account_url = env.get("WORKBENCH_ACCOUNT_URL", "")
        if account_url:
            account = urlsplit(account_url)
            if account.scheme != "https" or not account.hostname or account.username or account.password:
                raise ValueError("WORKBENCH_ACCOUNT_URL must be an HTTPS URL")
        api_key = env.get("WORKBENCH_CODEX_API_KEY_FILE")
        return cls(
            data_dir=data,
            workspace_dir=Path(env.get("WORKBENCH_WORKSPACE_DIR", str(data / "workspaces"))).resolve(),
            public_origin=origin,
            auth_mode=auth_mode,
            title=env.get("WORKBENCH_TITLE", "Codex Workbench"),
            account_url=account_url,
            codex_binary=env.get("WORKBENCH_CODEX_BINARY", "codex"),
            codex_home=Path(env.get("WORKBENCH_CODEX_HOME", str(data / "codex"))).resolve(),
            codex_api_key_file=Path(api_key).resolve() if api_key else None,
            script_runtime=env.get("WORKBENCH_SCRIPT_RUNTIME", ""),
            script_image=env.get("WORKBENCH_SCRIPT_IMAGE", "python:3.12-slim-bookworm"),
            model_allowlist=tuple(
                value.strip() for value in env.get(
                    "WORKBENCH_MODELS", "gpt-6.2-sol,gpt-6.1-sol,gpt-6.1-terra,gpt-6-luna,gpt-6-sol"
                ).split(",") if value.strip()
            ),
            enable_web_search=env.get("WORKBENCH_WEB_SEARCH", "1") == "1",
            task_timeout_seconds=positive(env, "WORKBENCH_TASK_TIMEOUT", 240),
            max_file_bytes=positive(env, "WORKBENCH_FILE_MIB", 8) * MIB,
            max_owner_bytes=positive(env, "WORKBENCH_USER_STORAGE_MIB", 32) * MIB,
            max_total_bytes=positive(env, "WORKBENCH_TOTAL_STORAGE_MIB", 128) * MIB,
            max_jobs_per_hour=positive(env, "WORKBENCH_JOBS_PER_HOUR", 8),
            max_queue_depth=positive(env, "WORKBENCH_MAX_QUEUE_DEPTH", 12),
            daily_tokens=positive(env, "WORKBENCH_DAILY_TOKENS", 200_000),
            min_free_bytes=positive(env, "WORKBENCH_MIN_FREE_MIB", 500) * MIB,
        )

    def prepare(self):
        self.data_dir.mkdir(mode=0o770, parents=True, exist_ok=True)


def positive(env, name, default):
    value = int(env.get(name, default))
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value
