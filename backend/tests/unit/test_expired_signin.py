"""An expired Spotify sign-in asks the user to sign in again (issue #432).

Spotify ends a sign-in 180 days after the user authorised the app, and answers
the next refresh with ``400 invalid_grant``. That used to surface as a 500 with
the session left valid, and as ``failure_code="unknown"`` in the job history.
The tests drive the real ``TokenManager`` and ``SpotifyService``; only
Spotify's HTTP responses are faked.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.jobs import locks, playlist_update
from app.main import app
from app.models import Playlist, SyncLog, User
from app.models.session import Session
from app.rate_limit import limiter
from app.services import spotify as spotify_module
from app.services import token_manager as token_manager_module
from app.services.credentials import SpotifySignInExpiredError, find_reauth_error
from app.services.encryption import get_encryption_service
from app.services.playlist_builder import describe_build_failure
from app.services.session import get_session_service
from app.services.spotify import SPOTIFY_TOKEN_URL, SpotifyService
from tests.job_patches import JOB_MODULES_WITH_SESSIONS

INVALID_GRANT = {"error": "invalid_grant", "error_description": "Refresh token expired"}
EXPIRED_DETAIL = "Your Spotify sign-in has expired. Please sign in again."

_RealAsyncClient = httpx.AsyncClient


def _fake_spotify(monkeypatch, token_response, *, api_status=200):
    """Answer every token request with ``token_response`` and the API with ``api_status``."""

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == SPOTIFY_TOKEN_URL:
            return token_response()
        return httpx.Response(api_status, json={"items": [], "total": 0, "next": None})

    monkeypatch.setattr(
        spotify_module.httpx,
        "AsyncClient",
        lambda *args, **kwargs: _RealAsyncClient(transport=httpx.MockTransport(handler)),
    )


@pytest_asyncio.fixture
async def maker(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(token_manager_module, "async_session_maker", maker)
    for module in JOB_MODULES_WITH_SESSIONS:
        monkeypatch.setattr(f"{module}.async_session_maker", maker)
    monkeypatch.setattr(token_manager_module.TokenManager, "_user_locks", {})
    monkeypatch.setattr(locks, "playlist_write_lock", asyncio.Lock())
    monkeypatch.setattr(locks, "library_sync_lock", asyncio.Lock())
    monkeypatch.setattr(limiter, "enabled", False)
    yield maker
    await engine.dispose()


async def _seed(maker, *, access_token_valid=False) -> dict[str, str]:
    """A signed-in user with one playlist; returns the request headers."""
    encryption = get_encryption_service()
    async with maker() as db:
        user = User(
            spotify_id="me",
            access_token=encryption.encrypt("access"),
            refresh_token=encryption.encrypt("refresh"),
            token_expires_at=datetime.now(UTC) + timedelta(hours=1 if access_token_valid else -1),
        )
        db.add(user)
        await db.flush()
        db.add(Playlist(user_id=user.id, name="P", spotify_playlist_id="sp1"))
        session, session_id = await get_session_service().create_session(db, user.id)
        csrf = session.csrf_token
        await db.commit()
    return {"Cookie": f"session_id={session_id}; csrf_token={csrf}", "X-CSRF-Token": csrf}


@pytest_asyncio.fixture
async def client(maker):
    async def _db():
        async with maker() as db:
            yield db

    app.dependency_overrides[get_db] = _db
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with _RealAsyncClient(transport=transport, base_url="https://test") as client:
        yield client
    app.dependency_overrides.pop(get_db)


async def _sessions(maker):
    async with maker() as db:
        return (await db.execute(select(Session))).scalars().all()


@pytest.mark.asyncio
@pytest.mark.parametrize("access_token_valid", [False, True], ids=["just-in-time refresh", "401 retry"])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/podcasts/sync"),
        ("GET", "/api/playlists/spotify-playlists"),
        ("POST", "/api/playlists/1/run"),
        ("POST", "/api/playlists/run-all"),
    ],
)
async def test_routes_sign_out_with_a_clear_message(maker, client, monkeypatch, method, path, access_token_valid):
    headers = await _seed(maker, access_token_valid=access_token_valid)
    _fake_spotify(monkeypatch, lambda: httpx.Response(400, json=INVALID_GRANT), api_status=401)

    response = await client.request(method, path, headers=headers)

    assert response.status_code == 401
    assert response.json()["detail"] == EXPIRED_DETAIL
    assert any(c.startswith("session_id=") and "Max-Age=0" in c for c in response.headers.get_list("set-cookie"))
    assert await _sessions(maker) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token_response",
    [
        lambda: httpx.Response(503),
        lambda: httpx.Response(429),
        lambda: httpx.Response(400, json={"error": "invalid_client"}),
        lambda: httpx.Response(400, text="not json"),
        lambda: httpx.Response(400, json=["invalid_grant"]),
    ],
    ids=["503", "429", "invalid_client", "not json", "not an object"],
)
async def test_other_refresh_failures_keep_the_user_signed_in(maker, client, monkeypatch, token_response):
    headers = await _seed(maker)
    _fake_spotify(monkeypatch, token_response)

    response = await client.post("/api/podcasts/sync", headers=headers)

    assert response.status_code >= 500
    assert len(await _sessions(maker)) == 1


@pytest.mark.asyncio
async def test_network_error_is_not_an_expired_signin(monkeypatch):
    def unreachable():
        raise httpx.ConnectError("no route")

    _fake_spotify(monkeypatch, unreachable)
    with pytest.raises(httpx.ConnectError):
        await SpotifyService().refresh_access_token("refresh")


@pytest.mark.asyncio
async def test_jobs_record_signin_expired(maker, monkeypatch):
    await _seed(maker)
    _fake_spotify(monkeypatch, lambda: httpx.Response(400, json=INVALID_GRANT))

    await playlist_update.update_all_playlists()

    async with maker() as db:
        codes = {row.job_type: row.failure_code for row in (await db.execute(select(SyncLog))).scalars()}
        last_run_error = (await db.execute(select(Playlist.last_run_error))).scalar_one()
    assert codes == {"library_sync": "signin_expired", "playlist_update": "signin_expired"}
    assert last_run_error == EXPIRED_DETAIL
    # A job has no request to answer, so it leaves the sessions alone.
    assert len(await _sessions(maker)) == 1


def test_wrapped_error_is_found():
    try:
        raise RuntimeError("wrapped") from SpotifySignInExpiredError("rejected")
    except RuntimeError as e:
        wrapped = e

    assert isinstance(find_reauth_error(wrapped), SpotifySignInExpiredError)
    assert describe_build_failure(wrapped) == EXPIRED_DETAIL
    assert find_reauth_error(RuntimeError("other")) is None
    assert find_reauth_error(None) is None
