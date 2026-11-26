from datetime import timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path, PurePosixPath
from secrets import compare_digest, token_urlsafe
from urllib.parse import urlsplit
import os
import time

import mistune
from flask import Flask, g, jsonify, redirect, render_template, request, send_file, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .auth import Auth, EntitlementUnavailable, NotEntitled, SignInError
from .settings import Settings
from .store import Rejected, Store


class ChatRenderer(mistune.HTMLRenderer):
    def image(self, text, url, title=None):
        return text


markdown = mistune.create_markdown(renderer=ChatRenderer(escape=True), plugins=["table", "strikethrough"])


def create_app(settings=None, *, auth=None, secret=None):
    settings = settings or Settings.from_env()
    settings.prepare()
    store = Store(settings)
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=secret or load_secret(),
        MAX_CONTENT_LENGTH=settings.max_file_bytes + 128 * 1024,
        MAX_FORM_MEMORY_SIZE=256 * 1024,
        MAX_FORM_PARTS=8,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        SESSION_REFRESH_EACH_REQUEST=False,
        SESSION_COOKIE_NAME=(
            ("__Host-" if settings.public_origin.startswith("https:") else "")
            + "workbench_" + sha256(settings.public_origin.encode()).hexdigest()[:12]
        ),
        SESSION_COOKIE_SECURE=settings.public_origin.startswith("https:"),
        SESSION_COOKIE_SAMESITE="Lax",
        TRUSTED_HOSTS=[urlsplit(settings.public_origin).hostname],
    )
    if auth is None and settings.auth_mode == "telegram":
        auth = Auth()
    app.extensions["workbench_store"] = store
    dummy_password = generate_password_hash(token_urlsafe(32))

    @app.context_processor
    def common():
        return {"site": settings, "csrf": csrf_token()}

    @app.after_request
    def secure(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            "form-action 'self'; img-src 'self' data:"
        )
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.before_request
    def authenticate():
        if request.endpoint in ("health", "static", "local_login", "telegram_start",
                                "telegram_callback", "logout") or request.endpoint is None:
            return
        g.account = None
        if "account_id" in session:
            account = store.account(session["account_id"])
            if account is not None and account["provider"] == settings.auth_mode:
                if account["provider"] == "local" and session.get("password_id") == password_id(account):
                    g.account = account
                elif account["provider"] == "telegram" and auth and auth.enabled:
                    if auth.is_entitled(account["subject"]):
                        g.account = account
                    else:
                        session.clear()
            else:
                session.clear()
        if (request.path.startswith("/api/") or request.endpoint == "download") and not g.account:
            raise Rejected("Sign in with an eligible account to continue.", 401)
        if request.method in {"POST", "PUT", "DELETE", "PATCH"}:
            check_csrf(request.headers.get("X-CSRF-Token", ""))

    @app.errorhandler(Rejected)
    def rejected(error):
        return error_response(str(error), error.status)

    @app.errorhandler(EntitlementUnavailable)
    def unavailable(_error):
        return error_response("Subscription verification is temporarily unavailable. Try again shortly.", 503)

    @app.errorhandler(413)
    def too_large(_error):
        return error_response("File or request exceeds the upload limit.", 413)

    def render_login(error=None):
        return render_template(
            "login.html",
            error=error,
            local_enabled=settings.auth_mode == "local",
            telegram_enabled=settings.auth_mode == "telegram" and auth and auth.enabled,
        )

    def error_response(message, status):
        if request.path.startswith("/api/"):
            return jsonify(error=message), status
        return render_login(message), status

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.get("/")
    def index():
        if g.account:
            return render_template("workspace.html", account=g.account)
        return render_login()

    @app.post("/auth/local")
    def local_login():
        if settings.auth_mode != "local":
            return error_response("Local sign-in is unavailable.", 404)
        check_csrf(request.form.get("csrf", ""))
        source = request.remote_addr or "unknown"
        if not store.permit_login(source):
            return render_login("Too many sign-in attempts. Try again in a few minutes."), 429
        user = request.form.get("username", "").strip().lower()[:128]
        password = request.form.get("password", "")[:512]
        account = store.local_account(user)
        if not check_password_hash(account["password_hash"] if account else dummy_password, password) or account is None:
            return render_login("Check your username and password."), 401
        sign_in(account["id"], password_id(account))
        return redirect(url_for("index"))

    @app.post("/auth/telegram/start")
    def telegram_start():
        check_csrf(request.form.get("csrf", ""))
        if settings.auth_mode != "telegram" or not auth or not auth.enabled:
            return error_response("Telegram sign-in is unavailable.", 503)
        flow = {"state": token_urlsafe(32), "nonce": token_urlsafe(32), "verifier": token_urlsafe(48)}
        session["telegram_login"] = {**flow, "created": int(time.time())}
        return redirect(auth.authorization_url(**flow), code=303)

    @app.get("/auth/telegram/callback")
    def telegram_callback():
        flow = session.pop("telegram_login", None)
        supplied_state = request.args.get("state", "")
        code = request.args.get("code", "")
        if settings.auth_mode != "telegram" or not auth or not auth.enabled:
            return error_response("Telegram sign-in is unavailable.", 503)
        if (not flow or time.time() - flow["created"] > 600
                or len(request.args.getlist("state")) != 1 or len(request.args.getlist("code")) != 1
                or not compare_digest(supplied_state.encode(), flow["state"].encode())
                or not code or len(code) > 2048):
            return render_login("Sign-in expired or was canceled. Start again."), 400
        try:
            identity = auth.sign_in(code=code, nonce=flow["nonce"], verifier=flow["verifier"])
        except NotEntitled:
            return render_login("An active subscription is required."), 403
        except SignInError:
            return render_login("Telegram could not verify this sign-in. Start again."), 401
        owner = store.upsert_account("telegram", identity.subject, identity.name)
        sign_in(owner)
        return redirect(url_for("index"))

    @app.post("/auth/logout")
    def logout():
        check_csrf(request.form.get("csrf", ""))
        session.clear()
        return redirect(url_for("index"))

    @app.get("/api/account")
    def account_details():
        stats = store.usage(g.account["id"])
        return {**stats, "name": g.account["name"]}

    @app.get("/api/models")
    def available_models():
        return {"models": store.models()}

    @app.get("/api/threads")
    def list_threads():
        return {"threads": store.threads(g.account["id"])}

    @app.post("/api/threads")
    def create_thread():
        return {"id": store.new_thread(g.account["id"])}, 201

    @app.get("/api/threads/<thread>")
    def thread_details(thread):
        data = store.thread(g.account["id"], thread)
        for turn in data["turns"]:
            if turn["answer"] is not None:
                turn["answer_html"] = markdown(turn.pop("answer"))
        return data

    @app.delete("/api/threads/<thread>")
    def delete_thread(thread):
        store.delete_thread(g.account["id"], thread)
        return "", 204

    @app.post("/api/threads/<thread>/turns")
    def submit_turn(thread):
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise Rejected("Invalid task request.")
        prompt = body.get("prompt", "")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 24_000:
            raise Rejected("Enter a message of up to 24,000 characters.")
        model_id, effort = body.get("model"), body.get("effort")
        if not isinstance(model_id, str) or not isinstance(effort, str):
            raise Rejected("Choose an available model and reasoning effort.")
        models = store.models()
        if not models:
            raise Rejected("The Codex worker is unavailable.", 503)
        model = next((item for item in models if item["id"] == model_id), None)
        if "astra" in model_id.lower() or not model or effort not in model["efforts"]:
            raise Rejected("Choose an available model and reasoning effort.")
        job = store.enqueue(g.account["id"], thread, prompt.strip(), model_id, effort)
        return {"id": job}, 202

    @app.post("/api/threads/<thread>/files")
    def upload_file(thread):
        upload = request.files.get("file")
        if upload is None or not upload.filename or PurePosixPath(upload.filename).name != upload.filename:
            raise Rejected("Choose a file with a valid filename.")
        file_id = store.upload(g.account["id"], thread, upload.filename, upload.read(settings.max_file_bytes + 1))
        return {"id": file_id}, 201

    @app.get("/files/<file_id>")
    def download(file_id):
        file = store.file(g.account["id"], file_id)
        return send_file(
            BytesIO(file["data"]), as_attachment=True, download_name=file["name"], mimetype="application/octet-stream"
        )

    @app.delete("/api/files/<file_id>")
    def delete_file(file_id):
        store.delete_file(g.account["id"], file_id)
        return "", 204

    return app


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = token_urlsafe(32)
    return session["csrf"]


def check_csrf(token):
    expected = session.get("csrf")
    if not expected or not compare_digest(expected.encode(), token.encode()):
        raise Rejected("This request expired. Reload the page and try again.", 403)


def password_id(account):
    return sha256(account["password_hash"].encode()).hexdigest()


def sign_in(account_id, fingerprint=None):
    session.clear()
    session.permanent = True
    session["account_id"] = account_id
    if fingerprint:
        session["password_id"] = fingerprint


def load_secret():
    path = os.environ.get("WORKBENCH_SECRET_FILE")
    if not path:
        raise RuntimeError("Set WORKBENCH_SECRET_FILE to a private session key file")
    secret = Path(path).read_bytes().strip()
    if len(secret) < 32:
        raise RuntimeError("The session key must be at least 32 bytes")
    return secret
