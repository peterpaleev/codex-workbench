from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import re

import pytest
from werkzeug.security import generate_password_hash

from workbench.app import create_app
from workbench.auth import EntitlementUnavailable, NotEntitled
from workbench.settings import Settings
from workbench.store import Rejected
from workbench.worker import run_job


CATALOG = [
    {"id": "gpt-test-sol", "label": "Test Sol", "efforts": ["low", "high"], "default_effort": "low"},
    {"id": "gpt-test-astra", "label": "Test Astra", "efforts": ["low"], "default_effort": "low"},
]
PASSWORD = "local-test-harness-passphrase"


@pytest.fixture()
def instance(tmp_path):
    settings = replace(
        Settings.from_env({"WORKBENCH_DATA_DIR": str(tmp_path), "WORKBENCH_AUTH_MODE": "local"}),
        min_free_bytes=1,
    )
    settings.workspace_dir.mkdir()
    app = create_app(settings, secret="test-session-key-only-used-by-pytest")
    app.testing = True
    store = app.extensions["workbench_store"]
    store.publish_models(CATALOG[:1])
    for username in ("alex", "robin"):
        store.upsert_account("local", username, username.title(), generate_password_hash(PASSWORD))
    return app, store, settings


def csrf(client):
    page = client.get("/")
    return re.search(rb'(?:name="csrf" value|data-csrf)="([^"]+)"', page.data)[1].decode()


def sign_in(client, name="alex"):
    assert client.post("/auth/local", data={
        "username": name, "password": PASSWORD, "csrf": csrf(client),
    }).status_code == 302
    return {"X-CSRF-Token": csrf(client)}


def upload(client, headers, thread, name, data):
    return client.post(
        f"/api/threads/{thread}/files", data={"file": (BytesIO(data), name)}, headers=headers,
    )


def submit(client, headers, thread, *, model="gpt-test-sol", effort="high"):
    return client.post(
        f"/api/threads/{thread}/turns", headers=headers,
        json={"prompt": "Read my attached file and write a summary.", "model": model, "effort": effort},
    )


class FixtureRunner:
    def run(self, *, prompt, workspace, model, effort, thread_id, progress):
        assert model == "gpt-test-sol"
        assert effort == "high"
        assert prompt.startswith("Read")
        assert (workspace / "inputs" / "source.txt").read_bytes() == b"fixture source"
        assert thread_id in (None, "fixture-thread")
        progress("Running a fixture")
        (workspace / "outputs" / "summary.txt").write_bytes(b"fixture result")
        return SimpleNamespace(
            text="**Summary** <script>alert(1)</script>\n\n[x](javascript:alert%281%29)",
            thread_id="fixture-thread", input_tokens=200, output_tokens=80, cached_input_tokens=30,
        )


def test_full_chat_workflow_and_account_isolation(instance):
    app, store, settings = instance
    alex, robin = app.test_client(), app.test_client()
    assert alex.get("/api/account").status_code == 401
    headers = sign_in(alex)
    robin_headers = sign_in(robin, "robin")

    assert alex.post("/api/threads").status_code == 403
    assert alex.get("/api/models").json["models"] == CATALOG[:1]
    thread = alex.post("/api/threads", headers=headers).json["id"]
    file = upload(alex, headers, thread, "source.txt", b"fixture source").json["id"]
    assert upload(alex, headers, thread, "../escape.txt", b"invalid").status_code == 400
    assert robin.get(f"/api/threads/{thread}").status_code == 404
    assert robin.get(f"/files/{file}").status_code == 404
    assert robin.delete(f"/api/files/{file}", headers=robin_headers).status_code == 404

    assert submit(alex, headers, thread, model="gpt-test-astra").status_code == 400
    assert submit(alex, headers, thread, effort="ultra").status_code == 400
    job = submit(alex, headers, thread)
    assert job.status_code == 202
    assert submit(alex, headers, thread).status_code == 409
    assert upload(alex, headers, thread, "busy.txt", b"blocked").status_code == 409
    run_job(store, settings, FixtureRunner(), None, store.claim())
    data = alex.get(f"/api/threads/{thread}").json
    first_turn = data["turns"][0]
    assert first_turn["status"] == "done"
    assert "<strong>Summary</strong>" in first_turn["answer_html"]
    assert "<script>" not in first_turn["answer_html"]
    assert 'href="javascript:' not in first_turn["answer_html"]
    generated = next(entry for entry in data["files"] if entry["kind"] == "output")
    response = alex.get(f"/files/{generated['id']}")
    assert response.data == b"fixture result"
    assert response.headers["Content-Disposition"].startswith("attachment;")
    assert response.headers["Cache-Control"] == "no-store"
    assert robin.get(f"/files/{generated['id']}").status_code == 404

    assert submit(alex, headers, thread).status_code == 202
    next_job = store.claim()
    assert next_job["codex_thread"] == "fixture-thread"
    run_job(store, settings, FixtureRunner(), None, next_job)

    usage = alex.get("/api/account").json
    assert usage["today_tokens"] == 560
    assert usage["input_tokens"] == 400
    assert usage["cached_input_tokens"] == 60
    assert usage["storage_bytes"] == len(b"fixture sourcefixture result")
    assert robin.get("/api/account").json["input_tokens"] is None
    assert alex.delete(f"/api/threads/{thread}", headers=headers).status_code == 204
    assert alex.get("/api/account").json["today_tokens"] == 560
    assert alex.get("/api/account").json["storage_bytes"] == 0
    assert alex.get(f"/files/{generated['id']}").status_code == 404
    assert list(settings.workspace_dir.iterdir()) == []


def test_storage_and_daily_limits(instance):
    app, store, _ = instance
    client = app.test_client()
    headers = sign_in(client)
    store.settings = replace(store.settings, max_file_bytes=12, max_owner_bytes=16, daily_tokens=50)
    thread = client.post("/api/threads", headers=headers).json["id"]
    assert upload(client, headers, thread, "one.csv", b"1234567890123").status_code == 413
    assert upload(client, headers, thread, "one.csv", b"123456789012").status_code == 201
    assert upload(client, headers, thread, "two.csv", b"34567").status_code == 413
    assert upload(client, headers, thread, "one.csv", b"12").status_code == 201
    assert upload(client, headers, thread, "two.csv", b"34567").status_code == 201
    assert submit(client, headers, thread).status_code == 202
    job = store.claim()
    store.finish(job["id"], answer="Finished.", usage=(30, 20, None))
    assert submit(client, headers, thread).status_code == 429
    store.publish_models([])
    assert submit(client, headers, thread).status_code == 503


class TelegramFixture:
    enabled = True
    entitled = True
    unavailable = False

    def authorization_url(self, *, state, nonce, verifier):
        self.nonce = nonce
        self.verifier = verifier
        return f"https://oauth.example.test/auth?state={state}"

    def sign_in(self, *, code, nonce, verifier):
        assert (nonce, verifier) == (self.nonce, self.verifier)
        assert code == "fixture-code"
        if not self.is_entitled("12345"):
            raise NotEntitled()
        return SimpleNamespace(subject="12345", name="Telegram user")

    def is_entitled(self, subject):
        assert subject == "12345"
        if self.unavailable:
            raise EntitlementUnavailable()
        return self.entitled


def telegram_start(client):
    response = client.post("/auth/telegram/start", data={"csrf": csrf(client)})
    assert response.status_code == 303
    return parse_qs(urlsplit(response.location).query)["state"][0]


def test_telegram_gate_and_revocation(instance):
    _, _, settings = instance
    auth = TelegramFixture()
    telegram = replace(settings, auth_mode="telegram")
    app = create_app(telegram, auth=auth, secret="telegram-test-session-key")
    store = app.extensions["workbench_store"]
    store.publish_models(CATALOG[:1])
    client = app.test_client()
    assert b"Continue with Telegram" in client.get("/").data
    assert client.post("/auth/local").status_code == 404
    telegram_start(client)
    assert client.get("/auth/telegram/callback?state=wrong&code=fixture-code").status_code == 400
    auth.entitled = False
    state = telegram_start(client)
    assert client.get(f"/auth/telegram/callback?state={state}&code=fixture-code").status_code == 403
    auth.entitled = True
    state = telegram_start(client)
    callback = client.get(f"/auth/telegram/callback?state={state}&code=fixture-code")
    assert callback.status_code == 302
    assert client.get(f"/auth/telegram/callback?state={state}&code=fixture-code").status_code == 400

    headers = {"X-CSRF-Token": csrf(client)}
    thread = client.post("/api/threads", headers=headers).json["id"]
    assert submit(client, headers, thread).status_code == 202
    auth.unavailable = True
    assert client.get("/api/account").status_code == 503
    auth.unavailable = False
    auth.entitled = False
    job = store.claim()
    run_job(store, telegram, FixtureRunner(), auth, job)
    assert store.thread(job["owner"], thread)["turns"][0]["error"] == "An active subscription is required."
    assert client.get("/api/account").status_code == 401
    assert b"Continue with Telegram" in client.get("/").data


def test_lock_and_https_settings(tmp_path):
    settings = Settings.from_env({
        "WORKBENCH_DATA_DIR": str(tmp_path),
        "WORKBENCH_PUBLIC_ORIGIN": "https://chat.example.test",
    })
    app = create_app(settings, secret="locked-test-session-key")
    client = app.test_client()
    page = client.get("/", base_url="https://chat.example.test")
    assert b"Sign-in is currently unavailable." in page.data
    assert "__Host-" in page.headers["Set-Cookie"]
    assert "Secure" in page.headers["Set-Cookie"]
    assert client.get("/", base_url="https://wrong.example.test").status_code == 400
    assert client.get("/healthz", base_url="https://chat.example.test").json == {"status": "ok"}
    store = app.extensions["workbench_store"]
    settings = replace(settings, min_free_bytes=10**20)
    store.settings = settings
    with pytest.raises(Rejected) as failure:
        store.ensure_space()
    assert failure.value.status == 503
