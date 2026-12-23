from __future__ import annotations

import os
import unittest
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from authlib.integrations.base_client.errors import OAuthError
from fastapi import HTTPException
from joserfc.errors import JoseError
from sqlalchemy.exc import IntegrityError


os.environ.setdefault("DB_SERVER", "test-server")
os.environ.setdefault("DB_NAME", "test-db")
os.environ.setdefault("DB_USER", "test-user")
os.environ.setdefault("DB_PASSWORD", "test-password")

from app.api.routes import auth, portal  # noqa: E402
from app.core.config import require_session_secret, settings  # noqa: E402
from app.core.google_oauth import (  # noqa: E402
    GOOGLE_DISCOVERY_URL,
    GOOGLE_NONCE_SESSION_KEY,
    GoogleIdentityError,
    GoogleOAuthConfiguration,
    validate_google_identity,
)
import app.models.residential  # noqa: E402, F401
from app.models.browser_session import BrowserSession
from app.models.platform_login_event import PlatformLoginEvent
from app.models.user import User  # noqa: E402


CONFIGURATION = GoogleOAuthConfiguration(
    client_id="test-client-id",
    client_secret="test-client-secret",
    allowed_domain="csifpr.org",
    redirect_uri="https://servicios.csifpr.org/auth/google/callback",
)


class _Request:
    def __init__(self, session: dict | None = None):
        self.session = session if session is not None else {}
        if "user_id" in self.session and "session_version" not in self.session:
            self.session["session_version"] = 1

    def url_for(self, name: str, **path_params) -> str:
        if name != "static":
            raise AssertionError(f"Unexpected route name: {name}")
        return f"/static/{path_params['path']}"


class _Result:
    def __init__(self, values: list[object], *, rowcount: int | None = None):
        self.values = values
        self.rowcount = rowcount

    def scalars(self):
        return self

    def all(self):
        return self.values

    def scalar_one_or_none(self):
        if len(self.values) > 1:
            raise AssertionError("Expected at most one scalar result")
        return self.values[0] if self.values else None

    def scalar_one(self):
        if len(self.values) != 1:
            raise AssertionError("Expected exactly one scalar result")
        return self.values[0]


class _Database:
    def __init__(
        self,
        results: list[list[object]],
        *,
        commit_error: Exception | None = None,
        update_rowcount: int = 1,
    ):
        self.results = list(results)
        self.commit_error = commit_error
        self.update_rowcount = update_rowcount
        self.statements = []
        self.commits = 0
        self.rollbacks = 0
        self.added = []

    def execute(self, statement):
        self.statements.append(statement)
        if getattr(statement, "is_delete", False):
            return _Result([], rowcount=0)
        if getattr(statement, "is_update", False):
            return _Result([], rowcount=self.update_rowcount)
        if not self.results:
            raise AssertionError("Unexpected database query")
        return _Result(self.results.pop(0))

    def add(self, value):
        self.added.append(value)

    def commit(self):
        self.commits += 1
        if self.commit_error:
            raise self.commit_error

    def rollback(self):
        self.rollbacks += 1

    def refresh(self, user):
        user.google_sub = "google-subject-123"
        user.session_version = int(user.session_version or 1) + 1


def _user(
    user_id: int,
    *,
    email: str = "employee@csifpr.org",
    google_sub: str | None = None,
    is_active: bool = True,
) -> User:
    user = User(
        username=f"user-{user_id}",
        email=email,
        google_sub=google_sub,
        password_hash="local-password-hash",
        role="user",
        is_active=is_active,
        session_version=1,
    )
    user.user_id = user_id
    return user


def _claims(**overrides) -> dict:
    claims = {
        "iss": "https://accounts.google.com",
        "aud": CONFIGURATION.client_id,
        "exp": 9_999_999_999,
        "nonce": "expected-nonce",
        "email_verified": True,
        "hd": CONFIGURATION.allowed_domain,
        "sub": "google-subject-123",
        "email": "employee@csifpr.org",
    }
    claims.update(overrides)
    return claims


@contextmanager
def _enabled_configuration():
    with patch.multiple(
        settings,
        GOOGLE_OAUTH_ENABLED=True,
        GOOGLE_CLIENT_ID=CONFIGURATION.client_id,
        GOOGLE_CLIENT_SECRET=CONFIGURATION.client_secret,
        GOOGLE_ALLOWED_DOMAIN=CONFIGURATION.allowed_domain,
        GOOGLE_REDIRECT_URI=CONFIGURATION.redirect_uri,
    ):
        yield


class SessionAndLocalLoginTests(unittest.TestCase):
    def test_missing_or_short_session_secret_is_rejected(self):
        for session_secret in (None, "too-short"):
            with self.subTest(session_secret=session_secret):
                with patch.object(settings, "SESSION_SECRET", session_secret):
                    with self.assertRaisesRegex(RuntimeError, "32 random characters"):
                        require_session_secret()

    @patch.object(auth, "local_login_retry_after", return_value=0)
    def test_local_login_rejects_inactive_user(self, _guard):
        request = _Request()
        db = _Database([[_user(1, is_active=False)]])
        response = auth.login(
            request=request,
            csrf_token=auth._faro_login_csrf_token(request),
            username="user-1",
            password="not-checked",
            db=db,
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("user_id", request.session)

    def test_logout_clears_app_session_and_requires_google_account_selection(self):
        request = _Request({
            "user_id": 7,
            "session_version": 1,
            "other": "value",
        })

        request.session["logout_csrf_token"] = "logout-test"
        request.session["browser_session"] = "browser-test"
        db = _Database([])
        response = auth.logout(request, csrf_token="logout-test", db=db)
        self.assertEqual(db.commits, 1)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/home")
        self.assertEqual(
            request.session,
            {auth._GOOGLE_ACCOUNT_SELECTION_SESSION_KEY: True},
        )

    def test_google_button_is_on_home_and_only_when_fully_configured(self):
        request = _Request()
        with patch.object(settings, "GOOGLE_OAUTH_ENABLED", False):
            disabled_response = portal.portal_home(request, _Database([]))
        with _enabled_configuration():
            enabled_response = portal.portal_home(request, _Database([]))

        self.assertNotIn("Continuar con Google", disabled_response.body.decode())
        enabled_body = enabled_response.body.decode()
        self.assertIn("Continuar con Google", enabled_body)
        self.assertRegex(
            enabled_body,
            r'/static/css/ui-modern\.css\?v=[0-9a-f]{12}',
        )
        login_response = auth.login_page(
            request=request,
            next_path=None,
            db=_Database([]),
        )
        self.assertNotIn("Continuar con Google", login_response.body.decode())
        self.assertIn("Acceso local", login_response.body.decode())


class GoogleIdentityValidationTests(unittest.TestCase):
    def _validate(self, claims: dict):
        return validate_google_identity(
            claims,
            configuration=CONFIGURATION,
            expected_nonce="expected-nonce",
            now=1_000,
        )

    def test_valid_identity_is_normalized(self):
        subject, email = self._validate(_claims(email=" Employee@CSIFPR.ORG "))
        self.assertEqual(subject, "google-subject-123")
        self.assertEqual(email, "employee@csifpr.org")

    def test_nonce_mismatch_is_rejected(self):
        with self.assertRaises(GoogleIdentityError):
            self._validate(_claims(nonce="wrong-nonce"))

    def test_invalid_issuer_is_rejected(self):
        with self.assertRaises(GoogleIdentityError):
            self._validate(_claims(iss="https://attacker.example"))

    def test_invalid_audience_is_rejected(self):
        with self.assertRaises(GoogleIdentityError):
            self._validate(_claims(aud="another-client"))

    def test_multiple_audiences_require_authorized_party(self):
        with self.assertRaises(GoogleIdentityError):
            self._validate(_claims(aud=[CONFIGURATION.client_id, "another-client"]))
        subject, _ = self._validate(
            _claims(
                aud=[CONFIGURATION.client_id, "another-client"],
                azp=CONFIGURATION.client_id,
            )
        )
        self.assertEqual(subject, "google-subject-123")

    def test_expired_token_is_rejected(self):
        with self.assertRaises(GoogleIdentityError):
            self._validate(_claims(exp=1_000))

    def test_external_email_domain_is_rejected(self):
        with self.assertRaises(GoogleIdentityError):
            self._validate(_claims(email="employee@example.com"))

    def test_missing_or_incorrect_hosted_domain_is_rejected(self):
        for hosted_domain in (None, "example.com"):
            with self.subTest(hosted_domain=hosted_domain):
                with self.assertRaises(GoogleIdentityError):
                    self._validate(_claims(hd=hosted_domain))

    def test_unverified_email_is_rejected(self):
        with self.assertRaises(GoogleIdentityError):
            self._validate(_claims(email_verified=False))


class GoogleOAuthRouteTests(unittest.IsolatedAsyncioTestCase):
    def assert_browser_session(self, session, user_id, version):
        self.assertEqual(set(session), {"user_id", "session_version", "browser_session", "logout_csrf_token"})
        self.assertEqual((session["user_id"], session["session_version"]), (user_id, version))
        self.assertTrue(session["browser_session"])
        self.assertTrue(session["logout_csrf_token"])
        self.assertNotEqual(session["logout_csrf_token"], session["browser_session"])

    async def test_disabled_feature_flag_returns_not_found(self):
        with patch.object(settings, "GOOGLE_OAUTH_ENABLED", False):
            with self.assertRaises(HTTPException) as raised:
                await auth.google_login(_Request())
        self.assertEqual(raised.exception.status_code, 404)

    async def test_missing_configuration_returns_service_unavailable(self):
        with (
            patch.object(settings, "GOOGLE_OAUTH_ENABLED", True),
            patch.object(settings, "GOOGLE_CLIENT_ID", None),
        ):
            with self.assertRaises(HTTPException) as raised:
                await auth.google_login(_Request())
        self.assertEqual(raised.exception.status_code, 503)
        self.assertNotIn("client", raised.exception.detail.lower())

    async def test_google_login_forces_account_selection_after_logout(self):
        request = _Request({auth._GOOGLE_ACCOUNT_SELECTION_SESSION_KEY: True})
        oauth_response = object()
        client = MagicMock()
        client.authorize_redirect = AsyncMock(return_value=oauth_response)

        with (
            _enabled_configuration(),
            patch.object(auth, "new_google_nonce", return_value="new-nonce"),
            patch.object(auth, "create_google_oauth_client", return_value=client),
        ):
            response = await auth.google_login(request, _Database([[123]]))

        self.assertIs(response, oauth_response)
        client.authorize_redirect.assert_awaited_once_with(
            request,
            CONFIGURATION.redirect_uri,
            nonce="new-nonce",
            prompt="select_account",
        )
        self.assertNotIn(
            auth._GOOGLE_ACCOUNT_SELECTION_SESSION_KEY,
            request.session,
        )
        self.assertEqual(request.session[GOOGLE_NONCE_SESSION_KEY], "new-nonce")

    async def test_google_login_without_logout_keeps_normal_flow(self):
        request = _Request()
        client = MagicMock()
        client.authorize_redirect = AsyncMock(return_value=object())

        with (
            _enabled_configuration(),
            patch.object(auth, "new_google_nonce", return_value="new-nonce"),
            patch.object(auth, "create_google_oauth_client", return_value=client),
        ):
            await auth.google_login(request, _Database([[123]]))

        client.authorize_redirect.assert_awaited_once_with(
            request,
            CONFIGURATION.redirect_uri,
            nonce="new-nonce",
        )

    async def test_google_login_with_real_authlib_and_local_oidc_responses(self):
        """Exercise discovery, state, token exchange, signature and session without live Google."""
        from time import time
        from urllib.parse import parse_qs, urlencode, urlsplit

        import httpx
        from joserfc import jwt
        from joserfc.jwk import RSAKey
        from starlette.requests import Request

        key = RSAKey.generate_key(2048, parameters={"kid": "test-key"})
        session = {}
        db = _Database([[42], [_user(8, google_sub="google-subject-123")]])
        provider = "https://provider.test"
        metadata = {
            "issuer": "https://accounts.google.com",
            "authorization_endpoint": provider + "/authorize",
            "token_endpoint": provider + "/token",
            "jwks_uri": provider + "/keys",
            "id_token_signing_alg_values_supported": ["RS256"],
        }

        def request(path, **query):
            return Request({"type": "http", "scheme": "https", "method": "GET", "path": path,
                            "query_string": urlencode(query).encode(), "headers": [], "session": session})

        async def respond(req):
            if str(req.url) == GOOGLE_DISCOVERY_URL:
                return httpx.Response(200, json=metadata)
            if str(req.url) == metadata["jwks_uri"]:
                return httpx.Response(200, json={"keys": [key.as_dict(private=False)]})
            if str(req.url) == metadata["token_endpoint"]:
                self.assertEqual(req.method, "POST")
                fields = parse_qs(req.content.decode())
                self.assertEqual(fields["code"], ["test-code"])
                self.assertTrue(fields["code_verifier"][0])
                self.assertEqual(fields["redirect_uri"], [CONFIGURATION.redirect_uri])
                now = int(time())
                claims = _claims(iat=now, exp=now + 300, nonce=params["nonce"][0])
                token = jwt.encode({"alg": "RS256", "kid": "test-key"}, claims, key)
                return httpx.Response(200, json={"access_token": "test-access", "token_type": "Bearer",
                                                 "id_token": token})
            self.fail(f"Unexpected OIDC request to {req.url.host}")

        transport = httpx.MockTransport(respond)
        with (
            _enabled_configuration(),
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", transport.handle_async_request),
        ):
            login = await auth.google_login(request("/auth/google"), db)
            self.assertIn(login.status_code, (302, 303, 307))
            params = parse_qs(urlsplit(login.headers["location"]).query)
            self.assertEqual(params["nonce"], [session[GOOGLE_NONCE_SESSION_KEY]])
            self.assertIn("openid", params["scope"][0].split())
            self.assertEqual(params["code_challenge_method"], ["S256"])
            self.assertTrue(params["code_challenge"][0])
            self.assertNotIn("code_verifier", params)
            callback = request("/auth/google/callback", state=params["state"][0], code="test-code")
            response = await auth.google_callback(callback, db)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/home")
        self.assert_browser_session(session, 8, 1)
        self.assertEqual(db.commits, 2)
        self.assertEqual([type(row) for row in db.added], [BrowserSession])
        self.assertTrue(db.statements[-1].is_update)

    async def test_state_mismatch_from_authlib_is_rejected(self):
        request = _Request({GOOGLE_NONCE_SESSION_KEY: "expected-nonce"})
        client = MagicMock()
        client.authorize_access_token = AsyncMock(
            side_effect=OAuthError(error="mismatching_state")
        )
        with (
            _enabled_configuration(),
            patch.object(auth, "create_google_oauth_client", return_value=client),
        ):
            response = await auth.google_callback(request, _Database([]))
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("mismatching_state", response.body.decode())
        self.assertNotIn(GOOGLE_NONCE_SESSION_KEY, request.session)

    async def test_jose_validation_error_is_rejected(self):
        request = _Request({GOOGLE_NONCE_SESSION_KEY: "expected-nonce"})
        client = MagicMock()
        client.authorize_access_token = AsyncMock(
            side_effect=JoseError("invalid ID token")
        )
        with (
            _enabled_configuration(),
            patch.object(auth, "create_google_oauth_client", return_value=client),
        ):
            response = await auth.google_callback(request, _Database([]))
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("invalid ID token", response.body.decode())

    def assert_google_event(self, db, outcome, user_id, email="employee@csifpr.org"):
        self.assertEqual(db.commits, 1)
        events = [record for record in db.added if isinstance(record, PlatformLoginEvent)]
        self.assertEqual([(e.method, e.outcome, e.user_id, e.identifier) for e in events],
                         [("google", outcome, user_id, email)])

    async def test_only_verified_google_email_is_attributed(self):
        for verified, outcome, identifier in (
            (True, "denied_domain", "guest@example.net"),
            (False, "unverified", None),
        ):
            with self.subTest(verified=verified):
                response, request, db = await self._callback([], claims=_claims(
                    email="Guest@example.net", hd="example.net", email_verified=verified,
                ))
                self.assertEqual(response.status_code, 403)
                self.assertNotIn("user_id", request.session)
                self.assert_google_event(db, outcome, None, identifier)

    async def test_inactive_user_is_rejected(self):
        response, request, db = await self._callback(
            [[_user(1, google_sub="google-subject-123", is_active=False)]]
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("user_id", request.session)
        self.assert_google_event(db, "inactive", 1)

    async def test_unknown_user_is_sent_to_access_denied_page(self):
        response, request, db = await self._callback([[], []])
        response_body = response.body.decode()
        self.assertEqual(response.status_code, 403)
        self.assertIn("No tiene acceso habilitado", response_body)
        self.assertIn("cramirez@csifpr.org", response_body)
        self.assertNotIn("user_id", request.session)
        self.assert_google_event(db, "unknown_account", None)

    async def test_duplicate_email_is_rejected(self):
        response, request, db = await self._callback([[], [_user(1), _user(2)]])
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("cramirez@csifpr.org", response.body.decode())
        self.assertNotIn("user_id", request.session)
        self.assert_google_event(db, "identity_conflict", None)

    async def test_first_login_links_google_subject(self):
        user = _user(7)
        response, request, db = await self._callback([[], [user], [1]])
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/home")
        self.assertEqual(user.google_sub, "google-subject-123")
        self.assert_browser_session(request.session, 7, 2)
        self.assert_google_event(db, "success", 7)
        self.assertEqual(len(db.added), 3)
        self.assertEqual(sum(isinstance(r, BrowserSession) for r in db.added), 1)

    async def test_sql_server_unknown_rowcount_accepts_confirmed_link(self):
        user = _user(7)
        response, request, db = await self._callback(
            [[], [user], [1]],
            update_rowcount=-1,
        )
        self.assertEqual(response.status_code, 303)
        self.assert_browser_session(request.session, 7, 2)
        self.assertEqual(db.commits, 1)

    async def test_sql_server_unknown_rowcount_rejects_unconfirmed_link(self):
        user = _user(7)
        response, request, db = await self._callback(
            [[], [user], [0]],
            update_rowcount=-1,
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(db.rollbacks, 1)
        self.assertNotIn("user_id", request.session)

    async def test_link_integrity_error_rolls_back_and_rejects_login(self):
        user = _user(7)
        integrity_error = IntegrityError("UPDATE users", {}, Exception("duplicate"))
        request = _Request({GOOGLE_NONCE_SESSION_KEY: "expected-nonce"})
        db = _Database([[], [user], [1]], commit_error=integrity_error)
        client = MagicMock()
        client.authorize_access_token = AsyncMock(return_value={"userinfo": _claims()})
        with (
            _enabled_configuration(),
            patch.object(auth, "create_google_oauth_client", return_value=client),
        ):
            response = await auth.google_callback(request, db)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(db.rollbacks, 1)
        self.assertNotIn("user_id", request.session)

    async def test_previously_linked_identity_cannot_be_reassigned(self):
        user = _user(7)
        user.google_linked_at = object()
        response, request, db = await self._callback([[], [user]])
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("user_id", request.session)
        self.assert_google_event(db, "identity_conflict", 7)

    async def test_concurrent_google_link_change_is_rejected(self):
        user = _user(7)
        request = _Request({GOOGLE_NONCE_SESSION_KEY: "expected-nonce"})
        db = _Database([[], [user]], update_rowcount=0)
        client = MagicMock()
        client.authorize_access_token = AsyncMock(return_value={"userinfo": _claims()})
        with (
            _enabled_configuration(),
            patch.object(auth, "create_google_oauth_client", return_value=client),
        ):
            response = await auth.google_callback(request, db)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(db.rollbacks, 1)
        self.assertNotIn("user_id", request.session)

    async def test_existing_google_subject_logs_in_without_relinking(self):
        user = _user(8, google_sub="google-subject-123")
        response, request, db = await self._callback([[user]])
        self.assertEqual(response.status_code, 303)
        self.assert_browser_session(request.session, 8, 1)
        self.assert_google_event(db, "success", 8)
        self.assertEqual(len(db.statements), 2)
        self.assertTrue(db.statements[-1].is_delete)

    async def test_different_existing_google_subject_is_rejected(self):
        user = _user(9, google_sub="different-subject")
        response, request, db = await self._callback([[], [user]])
        self.assertEqual(response.status_code, 403)
        self.assertEqual(user.google_sub, "different-subject")
        self.assertNotIn("user_id", request.session)
        self.assert_google_event(db, "identity_conflict", 9)

    async def _callback(
        self,
        results: list[list[object]],
        *,
        update_rowcount: int = 1,
        claims: dict | None = None,
    ):
        request = _Request({GOOGLE_NONCE_SESSION_KEY: "expected-nonce"})
        db = _Database(results, update_rowcount=update_rowcount)
        client = MagicMock()
        client.authorize_access_token = AsyncMock(return_value={"userinfo": claims if claims is not None else _claims()})
        with (
            _enabled_configuration(),
            patch.object(auth, "create_google_oauth_client", return_value=client),
        ):
            response = await auth.google_callback(request, db)
        return response, request, db


if __name__ == "__main__":
    unittest.main()
