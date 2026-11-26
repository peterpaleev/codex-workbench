"""Telegram OAuth authentication with an optional local entitlement check."""

import base64
import gzip
import hashlib
import hmac
import json
import os
import re
import socket
from dataclasses import dataclass
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from urllib.parse import quote_plus, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import jwt


ISSUER = "https://oauth.telegram.org"
HTTP_TIMEOUT = 8
ENTITLEMENT_TIMEOUT = 4
TELEGRAM_ID = re.compile(r"[1-9][0-9]{0,15}")
MAX_RESPONSE = 65536


@dataclass(frozen=True)
class Identity:
    subject: str
    name: str


class SignInError(Exception):
    """Telegram could not verify the login."""


class NotEntitled(SignInError):
    """The authenticated identity lacks an active entitlement."""


class EntitlementUnavailable(Exception):
    """The entitlement source could not make a decision."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _telegram_json(opener, request):
    with opener.open(request, timeout=HTTP_TIMEOUT) as response:
        body = response.read(MAX_RESPONSE + 1)
        encoding = response.headers.get("Content-Encoding", "").lower()
    if len(body) > MAX_RESPONSE:
        raise ValueError("Telegram response exceeded its size limit")
    if encoding == "gzip":
        with gzip.GzipFile(fileobj=BytesIO(body)) as stream:
            body = stream.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            raise ValueError("Telegram response exceeded its size limit")
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError("Telegram returned an unexpected response")
    return payload


class _TelegramKeys(jwt.PyJWKClient):
    def __init__(self, opener):
        super().__init__(f"{ISSUER}/.well-known/jwks.json", timeout=HTTP_TIMEOUT)
        self.opener = opener

    def fetch_data(self):
        try:
            payload = _telegram_json(self.opener, Request(self.uri, headers={"Accept": "application/json"}))
        except (OSError, HTTPException, EOFError, ValueError) as error:
            raise jwt.PyJWKClientConnectionError("Unable to load Telegram signing keys") from error
        if self.jwk_set_cache is not None:
            self.jwk_set_cache.put(payload)
        return payload


class Entitlements:
    def __init__(self, settings=None):
        settings = os.environ if settings is None else settings
        self.socket_path = settings.get("WORKBENCH_ENTITLEMENT_SOCKET", "").strip()
        required = settings.get("WORKBENCH_REQUIRE_ENTITLEMENT", "1").strip()
        if required not in {"0", "1"}:
            raise ValueError("Set WORKBENCH_REQUIRE_ENTITLEMENT to 0 or 1")
        if self.socket_path and not Path(self.socket_path).is_absolute():
            raise ValueError("Set an absolute path for the entitlement socket")
        self.enabled = bool(self.socket_path or required == "0")

    def is_entitled(self, subject: str) -> bool:
        if not self.enabled or not TELEGRAM_ID.fullmatch(subject) or int(subject) >= 2**52:
            return False
        if not self.socket_path:
            return True
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(ENTITLEMENT_TIMEOUT)
                connection.connect(self.socket_path)
                connection.sendall(f"{subject}\n".encode("ascii"))
                with connection.makefile("rb") as stream:
                    result = stream.readline(16)
        except OSError as error:
            raise EntitlementUnavailable("The subscription check is temporarily unavailable.") from error
        if result not in {b"allow\n", b"deny\n"}:
            raise EntitlementUnavailable("The subscription check is temporarily unavailable.")
        return result == b"allow\n"


class Auth:
    def __init__(self, settings=None):
        settings = os.environ if settings is None else settings
        self.client_id = settings.get("WORKBENCH_TELEGRAM_CLIENT_ID", "").strip()
        secret_file = settings.get("WORKBENCH_TELEGRAM_CLIENT_SECRET_FILE", "").strip()
        self.redirect_uri = settings.get("WORKBENCH_TELEGRAM_REDIRECT_URI", "").strip()
        self.entitlements = Entitlements(settings)
        credentials = (self.client_id, secret_file, self.redirect_uri)
        self.enabled = False
        if not any(credentials):
            return
        if not all(credentials) or not TELEGRAM_ID.fullmatch(self.client_id):
            raise ValueError("Set a valid Telegram client ID, secret file, and redirect URI")
        callback = urlsplit(self.redirect_uri)
        loopback = callback.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not callback.hostname or callback.username or callback.password or callback.query
            or callback.fragment or callback.path != "/auth/telegram/callback"
            or (callback.scheme != "https" and not (callback.scheme == "http" and loopback))
        ):
            raise ValueError("Set a valid Telegram callback URL at /auth/telegram/callback")
        if not self.entitlements.enabled:
            return
        self._client_secret = Path(secret_file).read_text(encoding="utf-8").strip()
        if not self._client_secret:
            raise ValueError("Telegram client secret file is empty")
        self._http = build_opener(_NoRedirect)
        self._jwks = _TelegramKeys(self._http)
        self.enabled = True

    def authorization_url(self, *, state: str, nonce: str, verifier: str) -> str:
        if not self.enabled:
            raise SignInError("Telegram sign-in is unavailable.")
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        params = urlencode({
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": "openid profile",
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        return f"{ISSUER}/auth?{params}"

    def sign_in(self, *, code: str, nonce: str, verifier: str) -> Identity:
        if not self.enabled or not code or len(code) > 2048:
            raise SignInError("Telegram could not verify your sign-in.")
        claims = self._claims(self._exchange(code, verifier))
        # Telegram's authorization-code flow uses single-use codes and PKCE. Some
        # deployments also return the requested OIDC nonce in their ID token.
        if "nonce" in claims and (
            not isinstance(claims["nonce"], str)
            or not hmac.compare_digest(claims["nonce"].encode(), nonce.encode())
        ):
            raise SignInError("Telegram could not verify your sign-in.")
        telegram_id = claims.get("id")
        if type(telegram_id) is not int or not 0 < telegram_id < 2**52:
            raise SignInError("Telegram did not return a valid user ID.")
        subject = str(telegram_id)
        if not self.is_entitled(subject):
            raise NotEntitled("An active subscription is required.")
        name = claims.get("name")
        if not isinstance(name, str):
            name = ""
        return Identity(subject, name.strip()[:120] or f"Telegram user {subject}")

    def _exchange(self, code: str, verifier: str) -> str:
        credentials = f"{quote_plus(self.client_id)}:{quote_plus(self._client_secret)}"
        authorization = base64.b64encode(credentials.encode("ascii")).decode("ascii")
        data = urlencode({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "client_id": self.client_id,
            "code_verifier": verifier,
        }).encode("ascii")
        request = Request(f"{ISSUER}/token", data=data, headers={
            "Authorization": f"Basic {authorization}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        })
        try:
            token = _telegram_json(self._http, request)["id_token"]
            if not isinstance(token, str) or not 1 <= len(token) <= 16384:
                raise ValueError("Invalid ID token")
            return token
        except (OSError, HTTPException, EOFError, ValueError, KeyError) as error:
            raise SignInError("Telegram could not verify your sign-in.") from error

    def _claims(self, token: str) -> dict:
        try:
            key = self._jwks.get_signing_key_from_jwt(token)
            return jwt.decode(
                token, key.key, algorithms=["RS256", "ES256"], issuer=ISSUER,
                audience=self.client_id,
                options={"require": ["iss", "aud", "iat", "exp", "sub"], "strict_aud": True},
            )
        except jwt.PyJWTError as error:
            raise SignInError("Telegram could not verify your sign-in.") from error

    def is_entitled(self, subject: str) -> bool:
        return self.enabled and self.entitlements.is_entitled(subject)
