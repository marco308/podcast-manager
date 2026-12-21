"""Spotify client behaviour: removed endpoints, transient failures and 401s.

Covers issues #433 (library removal and playlist ``item`` entries), #434
(retries, timeout, token recovery on every call) and #437 (repeated episodes,
a truncated write described as such).
"""

import logging
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.jobs.cleanup import _played_uris_from_items
from app.services.library_sync import sync_library
from app.services.playlist_builder import PlaylistBuilder, describe_build_failure
from app.services.spotify import (
    HTTP_TIMEOUT,
    MAX_RETRIES,
    PlaylistTruncatedError,
    SpotifyService,
)


def _service(handler, **kwargs) -> tuple[SpotifyService, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(len(requests), request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(record))
    return SpotifyService(access_token="t", client=client, **kwargs), requests


class TestLibraryRemoval:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "uri"),
        [("unfollow_show", "spotify:show:abc"), ("unfollow_playlist", "spotify:playlist:abc")],
    )
    async def test_uses_the_library_endpoint(self, method, uri):
        service, requests = _service(lambda n, r: httpx.Response(200))

        await getattr(service, method)("abc")

        assert [(r.method, r.url.path, dict(r.url.params)) for r in requests] == [
            ("DELETE", "/v1/me/library", {"uris": uri})
        ]


class TestPlaylistEntries:
    @pytest.mark.parametrize("key", ["item", "track"])
    def test_played_episode_is_found_under_either_key(self, key):
        entry = {key: {"uri": "spotify:episode:e1", "resume_point": {"fully_played": True}}}
        assert _played_uris_from_items([entry]) == ["spotify:episode:e1"]

    def test_unavailable_and_unplayed_entries_are_left(self, caplog):
        unplayed = {"item": {"uri": "spotify:episode:e2", "resume_point": {"fully_played": False}}}
        with caplog.at_level(logging.WARNING):
            assert _played_uris_from_items([{"item": None}, unplayed]) == []
        assert not caplog.records

    def test_unknown_shape_is_reported(self, caplog):
        with caplog.at_level(logging.WARNING):
            assert _played_uris_from_items([{"renamed": {}}]) == []
        assert "neither 'item' nor 'track'" in caplog.text

    @pytest.mark.asyncio
    async def test_request_asks_for_item(self):
        service, requests = _service(lambda n, r: httpx.Response(200, json={"items": []}))
        await service.get_playlist_tracks("p")
        assert "items(item(uri" in requests[0].url.params["fields"]


class TestTransientFailures:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [500, 502, 503, 504])
    async def test_read_is_retried(self, status):
        service, requests = _service(lambda n, r: httpx.Response(status if n == 1 else 200, json={"id": "me"}))
        assert await service.get_current_user() == {"id": "me"}
        assert len(requests) == service.api_calls_used == 2

    @pytest.mark.asyncio
    async def test_network_error_is_retried_then_raised(self):
        def drop(n, request):
            raise httpx.ReadTimeout("slow", request=request)

        service, requests = _service(drop)
        with pytest.raises(httpx.ReadTimeout):
            await service.get_current_user()
        assert len(requests) == MAX_RETRIES

    @pytest.mark.asyncio
    async def test_creating_a_playlist_is_never_repeated(self):
        """It may have gone through, and a second one would be a duplicate."""

        def drop(n, request):
            raise httpx.ReadTimeout("slow", request=request)

        service, requests = _service(drop)
        with pytest.raises(httpx.ReadTimeout):
            await service.create_playlist("P")
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_client_error_is_not_retried(self):
        service, requests = _service(lambda n, r: httpx.Response(404))
        with pytest.raises(httpx.HTTPStatusError):
            await service.get_current_user()
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_own_client_gets_the_timeout(self):
        async with SpotifyService() as service:
            assert service._client.timeout == HTTP_TIMEOUT


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [("get_show_episodes", "s"), ("get_playlist_tracks", "p"), ("get_current_user",)])
async def test_reads_recover_from_a_401(call):
    refresh = AsyncMock(return_value="fresh")
    service, requests = _service(
        lambda n, r: httpx.Response(200 if r.headers["Authorization"] == "Bearer fresh" else 401, json={}),
        on_unauthorized=refresh,
    )
    method, *args = call
    assert await getattr(service, method)(*args) == {}
    refresh.assert_awaited_once_with("t")
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_episode_repeated_across_pages_is_counted_once():
    """A release between two page reads shifts the list by one."""
    newest = [{"id": f"e{i}", "is_playable": True} for i in range(50)]
    second = [newest[-1], {"id": "e50", "is_playable": True}]
    spotify = MagicMock()
    spotify.get_show_episodes = AsyncMock(
        side_effect=[{"items": newest, "next": "more"}, {"items": second, "next": None}]
    )
    builder = PlaylistBuilder(MagicMock(), MagicMock(id=1), token_manager=MagicMock())
    items, complete = await builder._walk_from_head(spotify, "s", None)
    assert [ep["id"] for ep in items] == [f"e{i}" for i in range(51)]
    assert complete


@pytest.mark.asyncio
async def test_null_show_does_not_fail_the_sync():
    spotify = MagicMock()
    spotify.get_user_shows = AsyncMock(return_value={"items": [{"show": None}, None], "total": 2})
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock())
    result = await sync_library(db, spotify)
    assert result.synced == 0


def test_truncated_write_is_not_described_as_unchanged():
    message = describe_build_failure(PlaylistTruncatedError("x"))
    assert "missing episodes" in message
    assert "unchanged" not in message
