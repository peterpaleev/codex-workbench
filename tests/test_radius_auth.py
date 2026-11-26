import gzip
import hashlib
import importlib.util
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from workbench.auth import ISSUER, Auth, EntitlementUnavailable, Entitlements, Identity, NotEntitled, SignInError


ROOT = Path(__file__).resolve().parents[1]
CHECKER = importlib.util.spec_from_file_location(
    "checker", ROOT / "deploy" / "radius" / "check_entitlement.py",
)
checker = importlib.util.module_from_spec(CHECKER)
CHECKER.loader.exec_module(checker)


class TelegramTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        secret = self.path / "client-secret"
        secret.write_text("fake-client-secret", encoding="utf-8")
        self.settings = {
            "WORKBENCH_TELEGRAM_CLIENT_ID": "1234",
            "WORKBENCH_TELEGRAM_CLIENT_SECRET_FILE": str(secret),
            "WORKBENCH_TELEGRAM_REDIRECT_URI": "https://example.test/auth/telegram/callback",
            "WORKBENCH_REQUIRE_ENTITLEMENT": "0",
        }

    def test_telegram_is_optional_and_partial_config_fails(self):
        self.assertFalse(Auth({}).enabled)
        with self.assertRaises(ValueError):
            Auth({"WORKBENCH_TELEGRAM_CLIENT_ID": "1234"})

    def test_url_requests_profile_and_sha256_pkce(self):
        auth = Auth(self.settings)
        verifier = "a" * 43
        parsed = urlsplit(auth.authorization_url(state="state", nonce="nonce", verifier=verifier))
        self.assertEqual(parsed.netloc, "oauth.telegram.org")
        params = parse_qs(parsed.query)
        self.assertEqual(params["scope"], ["openid profile"])
        self.assertEqual(params["state"], ["state"])
        self.assertEqual(params["nonce"], ["nonce"])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(jwt.utils.base64url_decode(params["code_challenge"][0]), hashlib.sha256(verifier.encode()).digest())

    def test_signed_numeric_telegram_id_controls_access(self):
        auth = Auth(self.settings)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        current = int(datetime.now(timezone.utc).timestamp())
        claims = {
            "iss": ISSUER, "aud": "1234", "sub": "a-different-oidc-id", "iat": current,
            "exp": current + 60, "id": 5678, "name": "Taylor Test", "nonce": "expected",
        }
        for replacement, exception in [
            ({}, None),
            ({"iss": "https://example.test"}, SignInError),
            ({"aud": "another-client"}, SignInError),
            ({"aud": ["1234", "another-client"]}, SignInError),
            ({"exp": current - 1}, SignInError),
            ({"nonce": "unexpected"}, SignInError),
            ({"id": "5678"}, SignInError),
            ({"id": True}, SignInError),
            ({"id": 4321}, NotEntitled),
        ]:
            with self.subTest(replacement=replacement):
                token = jwt.encode({**claims, **replacement}, key, algorithm="RS256")
                with patch.object(auth._jwks, "get_signing_key_from_jwt", return_value=SimpleNamespace(key=key.public_key())), patch.object(
                    auth, "_exchange", return_value=token,
                ), patch.object(auth, "is_entitled", side_effect=lambda subject: subject == "5678"):
                    if exception:
                        with self.assertRaises(exception):
                            auth.sign_in(code="code", nonce="expected", verifier="verifier")
                    else:
                        self.assertEqual(
                            auth.sign_in(code="code", nonce="expected", verifier="verifier"),
                            Identity("5678", "Taylor Test"),
                        )

    def test_socket_errors_fail_closed(self):
        auth = Auth({**self.settings, "WORKBENCH_ENTITLEMENT_SOCKET": str(self.path / "check.sock")})
        with self.assertRaises(EntitlementUnavailable):
            auth.is_entitled("5678")
        self.assertFalse(auth.is_entitled("not-a-telegram-id"))

    def test_worker_entitlements_do_not_load_oauth_credentials(self):
        settings = {"WORKBENCH_TELEGRAM_CLIENT_SECRET_FILE": str(self.path / "does-not-exist")}
        self.assertFalse(Entitlements(settings).is_entitled("5678"))
        self.assertTrue(Entitlements({**settings, "WORKBENCH_REQUIRE_ENTITLEMENT": "0"}).is_entitled("5678"))
        entitlements = Entitlements({**settings, "WORKBENCH_ENTITLEMENT_SOCKET": str(self.path / "check.sock")})
        with self.assertRaises(EntitlementUnavailable):
            entitlements.is_entitled("5678")

    def test_telegram_requires_entitlement_by_default(self):
        settings = self.settings.copy()
        settings.pop("WORKBENCH_REQUIRE_ENTITLEMENT")
        self.assertFalse(Auth(settings).enabled)
        settings["WORKBENCH_ENTITLEMENT_SOCKET"] = str(self.path / "check.sock")
        self.assertTrue(Auth(settings).enabled)

    def test_compressed_oauth_response_is_bounded(self):
        auth = Auth(self.settings)
        response = BytesIO(gzip.compress(b'{"id_token":"signed-token"}'))
        response.headers = {"Content-Encoding": "gzip"}
        with patch.object(auth._http, "open", return_value=response):
            self.assertEqual(auth._exchange("code", "verifier"), "signed-token")
        response = BytesIO(gzip.compress(b" " * 70_000))
        response.headers = {"Content-Encoding": "gzip"}
        with patch.object(auth._http, "open", return_value=response), self.assertRaises(SignInError):
            auth._exchange("code", "verifier")


class RadiusTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "account.sqlite3"
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
                CREATE TABLE users (id INTEGER, telegram_id INTEGER, subscription_plan TEXT,
                    subscription_status TEXT, subscription_expires_at TEXT, subscription_started_at TEXT);
                CREATE TABLE device_accounts (id INTEGER, user_id INTEGER, device_kind TEXT, gb_quota INTEGER);
                CREATE TABLE usage_points (device_id INTEGER, bytes_up INTEGER, bytes_down INTEGER, sampled_at TEXT);
                INSERT INTO users VALUES (1, 1001, '100gb', 'active', '2099-02-15 00:00:00', '2099-01-16 00:00:00');
                INSERT INTO users VALUES (2, 1002, 'unlimited', 'active', '2099-01-16T12:00:00+02:00', NULL);
                INSERT INTO users VALUES (3, 1003, 'unlimited', 'inactive', '2099-02-15 00:00:00', NULL);
                INSERT INTO users VALUES (4, 1004, 'unlimited', 'active', NULL, NULL);
                INSERT INTO users VALUES (5, 1005, '100gb', 'active', '2099-02-15 00:00:00', NULL);
                INSERT INTO device_accounts VALUES (10, 1, 'primary', 100), (11, 1, 'friend', 100), (50, 5, 'primary', 100);
                INSERT INTO usage_points VALUES (10, 107374182400, 0, '2099-01-15 00:00:00');
                INSERT INTO usage_points VALUES (11, 107374182400, 0, '2099-01-16 00:02:00');
                INSERT INTO usage_points VALUES (50, 107374182400, 0, '2099-01-16 00:02:00');
            """)
        self.now = datetime(2099, 1, 16, 10, 0, tzinfo=timezone.utc)

    def test_active_expired_inactive_and_missing_accounts(self):
        for telegram_id, allowed in [(1001, True), (1002, False), (1003, False), (1004, True), (1005, False), (9999, False)]:
            with self.subTest(telegram_id=telegram_id):
                self.assertEqual(checker.active_subscription(self.database, telegram_id, self.now), allowed)

    def test_exhaustion_applies_at_quota_boundary(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO usage_points VALUES (10, 1, 107374182399, '2099-01-16 00:00:00.000000')")
        self.assertFalse(checker.active_subscription(self.database, 1001, self.now))

    def test_checker_socket_only_returns_access_decision(self):
        import socket

        for telegram_id, expected in [(b"1004\n", b"allow\n"), (b"1003\n", b"deny\n"), (b"1 OR 1=1\n", b"deny\n")]:
            with self.subTest(telegram_id=telegram_id):
                client, server = socket.socketpair()
                with client, ThreadPoolExecutor(max_workers=1) as executor:
                    result = executor.submit(checker.serve_connection, server, self.database)
                    client.settimeout(2)
                    client.sendall(telegram_id)
                    self.assertEqual(client.recv(32), expected)
                    self.assertEqual(client.recv(32), b"")
                    result.result(timeout=2)
