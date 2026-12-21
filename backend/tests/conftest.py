"""Test environment bootstrap.

Settings requires Spotify/crypto values at construction time; provide dummy
values so the suite runs without a real .env (locally and in CI). Real env
vars would still win, so none of these leak into a configured environment.
"""

import os

# 32 url-safe base64 bytes — a structurally valid Fernet key.
_DUMMY_FERNET_KEY = "QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUE="

os.environ.setdefault("SPOTIFY_CLIENT_ID", "test-client-id")
os.environ.setdefault("SPOTIFY_CLIENT_SECRET", "test-client-secret")
os.environ.setdefault("ENCRYPTION_KEY", _DUMMY_FERNET_KEY)
# Never the developer's real database: code that opens its own session
# (the SyncLog bookkeeping of a manual run, say) without a test patching it
# would otherwise write to ./data/podcast_manager.db. Each in-memory
# connection is a fresh, empty database, so such a write simply fails.
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")

import pytest  # noqa: E402
from sqlalchemy import event  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402


@event.listens_for(Engine, "connect")
def _enforce_foreign_keys(dbapi_connection, _connection_record):
    """Tests build their own engines; give them the app's foreign key rules."""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


@pytest.fixture(autouse=True)
def _no_transient_retry_delay(monkeypatch):
    """Retry transient Spotify failures without the real pause."""
    from app.services import spotify

    monkeypatch.setattr(spotify, "TRANSIENT_RETRY_DELAY_SECONDS", 0)


@pytest.fixture(autouse=True)
def _fresh_spotify_rate_window():
    """Empty the process-wide Spotify throttle window around every test.

    The window is shared by every ``SpotifyService`` (issue #314), so without
    this one test's requests would throttle the next.
    """
    from app.services import spotify

    spotify._shared_request_timestamps.clear()
    yield
    spotify._shared_request_timestamps.clear()
