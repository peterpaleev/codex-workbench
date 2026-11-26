from pathlib import Path
from tempfile import TemporaryDirectory
import logging
import time

from .auth import Entitlements, EntitlementUnavailable
from .runner import Runner, RunnerError
from .settings import Settings
from .store import Store, Rejected, check_name


logger = logging.getLogger("workbench.worker")


def run_job(store, settings, runner, auth, job):
    job_id, owner, thread = job["id"], job["owner"], job["thread"]
    try:
        account = store.account(owner)
        if account is None or account["provider"] != settings.auth_mode:
            raise Rejected("Account access changed. Sign in again.", 403)
        if account["provider"] == "telegram" and (not auth or not auth.is_entitled(account["subject"])):
            raise Rejected("An active subscription is required.", 403)
        store.ensure_space()
        with TemporaryDirectory(prefix="task-", dir=settings.workspace_dir) as directory:
            workspace = Path(directory)
            (workspace / "inputs").mkdir()
            (workspace / "outputs").mkdir()
            for file in store.job_files(owner, thread):
                check_name(file["name"])
                partition = "inputs" if file["kind"] == "input" else "outputs"
                path = workspace / partition / file["name"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(file["data"])
            result = runner.run(
                prompt=job["prompt"],
                workspace=workspace,
                model=job["model"],
                effort=job["effort"],
                thread_id=job["codex_thread"],
                progress=lambda message: store.progress(job_id, str(message)[:300]),
            )
            store.finish(
                job_id,
                answer=result.text[:250_000],
                codex_thread=result.thread_id,
                usage=token_values(result),
                files=generated_files(workspace, settings),
            )
    except Rejected as error:
        store.finish(job_id, error=str(error))
    except EntitlementUnavailable:
        store.finish(job_id, error="Subscription verification is temporarily unavailable. Try again shortly.")
    except RunnerError as error:
        store.finish(job_id, error=str(error), usage=token_values(error))
    except Exception as error:
        logger.warning("Task %s failed (%s)", job_id, type(error).__name__)
        store.finish(
            job_id, error="Codex could not complete this task. Try again shortly.", usage=token_values(error)
        )


def generated_files(workspace, settings):
    results = []
    size = 0
    for path in sorted((workspace / "outputs").iterdir()):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            check_name(path.name)
        except Rejected:
            continue
        length = path.stat().st_size
        if length <= settings.max_file_bytes and size + length <= settings.max_owner_bytes:
            results.append((path.name, path.read_bytes()))
            size += length
    return results


def token_values(result):
    values = (getattr(result, field, None) for field in ("input_tokens", "output_tokens", "cached_input_tokens"))
    return tuple(value if type(value) is int and 0 <= value < 2**50 else None for value in values)


def main():
    logging.basicConfig(level=logging.INFO)
    settings = Settings.from_env()
    settings.prepare()
    if settings.auth_mode == "disabled" or not settings.codex_api_key_file:
        raise SystemExit("Configure an authentication mode and a dedicated project API credential before starting the worker.")
    settings.workspace_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = Store(settings)
    runner = Runner(settings)
    auth = Entitlements() if settings.auth_mode == "telegram" else None
    if auth is not None and not auth.enabled:
        raise SystemExit("Configure a subscription verifier before starting the Telegram worker.")
    next_refresh = 0
    while True:
        if time.monotonic() > next_refresh:
            try:
                store.publish_models(runner.models())
                next_refresh = time.monotonic() + 300
            except Exception as error:
                logger.warning("Model discovery failed (%s)", type(error).__name__)
                store.publish_models([])
                next_refresh = time.monotonic() + 30
        if store.models():
            job = store.claim()
            if job:
                run_job(store, settings, runner, auth, job)
                continue
        time.sleep(1)


if __name__ == "__main__":
    main()
