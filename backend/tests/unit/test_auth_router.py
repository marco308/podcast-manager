"""Tests for auth-router fixes.

- Issue #172: the OAuth callback must re-validate the ``mobile_redirect_scheme``
  cookie against ``ALLOWED_REDIRECT_SCHEMES``. Only ``/login`` validated it, so
  a cookie planted from a sibling subdomain (``COOKIE_DOMAIN=.example.com``)
  would exfiltrate the single-use exchange code to an arbitrary URL scheme.
- Issue #173: ``POST /api/auth/mobile-exchange`` is unauthenticated, so its
  rate limit must key on client IP — the default session-cookie key hands a
  fresh bucket to every forged cookie value.
- Issue #182: ``secrets.compare_digest`` raises TypeError on non-ASCII str
  input, turning garbage in the CSRF header or OAuth state param into a 500.
- CodeQL py/log-injection: the callback's ``error`` query param is
  attacker-controlled, so CR/LF must not reach the log and forge extra lines.
"""

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Base
from app.rate_limit import limiter
from app.routers import auth as auth_module
from app.routers.auth import callback, login, validate_csrf_token
from app.services.session import SessionService


class TestCsrfCompareDigest:
    """Issue #182 — non-ASCII CSRF header must be a 403 mismatch, not a 500."""

    def test_non_ascii_csrf_header_is_403(self):
        session = MagicMock(csrf_token="tok123")
        with pytest.raises(HTTPException) as exc_info:
            validate_csrf_token(x_csrf_token="café☃", session=session)
        assert exc_info.value.status_code == 403

    def test_matching_token_still_passes(self):
        session = MagicMock(csrf_token="tok123")
        assert validate_csrf_token(x_csrf_token="tok123", session=session) is session

    def test_wrong_ascii_token_is_403(self):
        session = MagicMock(csrf_token="tok123")
        with pytest.raises(HTTPException) as exc_info:
            validate_csrf_token(x_csrf_token="nope", session=session)
        assert exc_info.value.status_code == 403


class TestOAuthStateCompareDigest:
    """Issue #182 — a non-ASCII state param is a mismatch, not a crash."""

    @pytest.mark.asyncio
    async def test_non_ascii_state_is_a_mismatch(self):
        # The state check runs before any DB or Spotify access, so mocks
        # for those collaborators are never touched.
        response = await callback(
            code="authcode",
            state="café☃",
            error=None,
            oauth_state="ascii-state",
            oauth_verifier="verifier",
            mobile_redirect_scheme=None,
            mobile_code_challenge=None,
            db=AsyncMock(),
            session_service=MagicMock(),
        )
        assert response.headers["location"].endswith("/login?error=login_expired")


def _patch_spotify(monkeypatch):
    """Stub the two SpotifyService instances the callback constructs."""
    token_data = {
        "access_token": "access-token",
        "refresh_token": "refresh-token",
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
    }
    instance = MagicMock()
    instance.exchange_code_for_tokens = AsyncMock(return_value=token_data)
    instance.get_current_user = AsyncMock(
        return_value={"id": "spotify-user", "display_name": "User", "email": "user@example.com"}
    )
    monkeypatch.setattr(auth_module, "SpotifyService", MagicMock(return_value=instance))


async def _run_callback(monkeypatch, mobile_redirect_scheme, mobile_code_challenge=None):
    """Drive the callback against an in-memory DB with Spotify stubbed out."""
    _patch_spotify(monkeypatch)
    monkeypatch.setattr(auth_module, "issue_exchange_code", AsyncMock(return_value="exchange-code-123"))

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    try:
        async with maker() as db:
            return await callback(
                code="authcode",
                state="the-state",
                error=None,
                oauth_state="the-state",
                oauth_verifier="verifier",
                mobile_redirect_scheme=mobile_redirect_scheme,
                mobile_code_challenge=mobile_code_challenge,
                db=db,
                session_service=SessionService(),
            )
    finally:
        await engine.dispose()


class TestCallbackSchemeRevalidation:
    """Issue #172 — the callback must not trust the redirect-scheme cookie."""

    @pytest.mark.asyncio
    async def test_allowed_scheme_redirects_to_app(self, monkeypatch):
        response = await _run_callback(monkeypatch, "podcastmanager")
        assert response.headers["location"] == "podcastmanager://auth/callback?code=exchange-code-123"

    @pytest.mark.asyncio
    async def test_planted_scheme_falls_through_to_web_flow(self, monkeypatch):
        response = await _run_callback(monkeypatch, "evilscheme")
        location = response.headers["location"]
        assert "evilscheme" not in location
        assert "exchange-code-123" not in location
        assert location == auth_module.settings.FRONTEND_URL

    @pytest.mark.asyncio
    async def test_planted_scheme_cookie_is_deleted(self, monkeypatch):
        response = await _run_callback(monkeypatch, "evilscheme")
        set_cookies = [v.decode() for k, v in response.raw_headers if k == b"set-cookie"]
        deletions = [c for c in set_cookies if c.startswith("mobile_redirect_scheme=")]
        assert deletions, "expected the planted cookie to be cleared"
        assert all("Max-Age=0" in c for c in deletions)


class TestCallbackErrorLogInjection:
    """CodeQL py/log-injection — the OAuth ``error`` param is logged, so strip line breaks."""

    @pytest.mark.asyncio
    async def test_crlf_in_error_param_does_not_reach_logs(self, caplog):
        forged = "access_denied\r\nINFO forged log line"
        with caplog.at_level(logging.DEBUG, logger="app.routers.auth"):
            response = await callback(
                code=None,
                state=None,
                error=forged,
                oauth_state=None,
                oauth_verifier=None,
                mobile_redirect_scheme=None,
                mobile_code_challenge=None,
                db=AsyncMock(),
                session_service=MagicMock(),
            )
        assert response.headers["location"].endswith("/login?error=login_failed")
        messages = [r.getMessage() for r in caplog.records]
        assert any("access_denied" in m for m in messages)
        assert not any("\r" in m or "\n" in m for m in messages)


class TestMobileExchangeRateLimitKey:
    """Issue #173 — rotating forged session cookies must not reset the bucket."""

    @pytest.fixture(autouse=True)
    def _reset_limiter(self):
        limiter.reset()
        yield
        limiter.reset()

    def test_rotating_session_cookies_share_one_ip_bucket(self):
        from app.main import app

        client = TestClient(app)
        body = {"code": "x" * 32}
        # 10/minute allowance — each request forges a different session_id,
        # which previously minted a fresh bucket per value.
        for i in range(10):
            response = client.post(
                "/api/auth/mobile-exchange",
                json=body,
                headers={"Cookie": f"session_id=forged-{i}"},
            )
            assert response.status_code == 401
        response = client.post(
            "/api/auth/mobile-exchange",
            json=body,
            headers={"Cookie": "session_id=forged-final"},
        )
        assert response.status_code == 429


class TestFailedLoginRedirects:
    """Issue #436 — the callback is a page the user is sitting on, so every
    failure goes back to the client instead of leaving them on raw JSON."""

    async def _fail(self, *, error=None, scheme=None):
        return await callback(
            code=None if error else "authcode",
            state="s",
            error=error,
            oauth_state="s",
            oauth_verifier="verifier",
            mobile_redirect_scheme=scheme,
            mobile_code_challenge=None,
            db=AsyncMock(),
            session_service=MagicMock(),
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scheme", [None, "podcastmanager", "evilscheme"])
    async def test_cancelled_on_spotify(self, scheme):
        response = await self._fail(error="access_denied", scheme=scheme)
        web = f"{auth_module.settings.FRONTEND_URL}/login"
        target = "podcastmanager://auth/callback" if scheme == "podcastmanager" else web
        assert response.headers["location"] == f"{target}?error=access_denied"
        cleared = {c.split("=")[0] for c in response.headers.getlist("set-cookie") if "Max-Age=0" in c}
        assert cleared == {
            auth_module.OAUTH_STATE_COOKIE_NAME,
            auth_module.OAUTH_VERIFIER_COOKIE_NAME,
            auth_module.MOBILE_REDIRECT_COOKIE,
            auth_module.MOBILE_CHALLENGE_COOKIE,
        }

    @pytest.mark.asyncio
    async def test_unexpected_error_does_not_leak_its_text(self, monkeypatch):
        monkeypatch.setattr(auth_module, "SpotifyService", MagicMock(side_effect=RuntimeError("secret detail")))
        response = await self._fail()
        assert response.headers["location"].endswith("/login?error=login_failed")

    @pytest.mark.asyncio
    async def test_web_login_clears_cookies_of_an_abandoned_app_login(self):
        response = await login(redirect_scheme=None, code_challenge=None)
        cookies = response.headers.getlist("set-cookie")
        for name in (auth_module.MOBILE_REDIRECT_COOKIE, auth_module.MOBILE_CHALLENGE_COOKIE):
            assert ["Max-Age=0" in c for c in cookies if c.startswith(f"{name}=")] == [True]
