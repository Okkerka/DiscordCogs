"""Optional matching and Google API transport ownership must remain bounded."""
import asyncio
import importlib
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from TidalPlayerExp.playback.models import SourceKind
from TidalPlayerExp.providers.youtube_resolver import YouTubeVideoMetadata


@pytest.mark.asyncio
async def test_optional_matching_deadline_includes_login(cog, monkeypatch):
    module = importlib.import_module(cog.__class__.__module__)
    monkeypatch.setattr(module, "YOUTUBE_MATCH_TIMEOUT", 0.01, raising=False)
    entered = asyncio.Event()
    async def login(*_):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(type(cog.tidal), "is_logged_in", login)
    monkeypatch.setattr(type(cog.tidal), "search", AsyncMock())
    video = YouTubeVideoMetadata("abcdefghijk", "Song", "Artist", 120, None)
    entry = await asyncio.wait_for(cog._youtube_entry(video, 42), 0.3)
    assert entered.is_set()
    assert entry.primary.kind is SourceKind.YOUTUBE
    assert entry.primary.identifier == "abcdefghijk"
    assert entry.meta["duration"] == 120
    cog.tidal.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_youtube_data_client_owns_session_and_redacts_api_key(monkeypatch):
    import aiohttp

    from TidalPlayerExp.providers.youtube_api import YouTubeDataClient

    secret = "AIzaSySuperSecretKey12345"

    class _FakeResponse:
        status = 200

        def __init__(self, payload):
            self._payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self, content_type=None):
            return self._payload

    class _FakeSession:
        def __init__(self, *, fail: bool = False):
            self.closed = False
            self.fail = fail
            self.calls = []

        def get(self, url, params=None):
            self.calls.append((url, dict(params or {})))
            if self.fail:
                raise RuntimeError(f"GET {url}?key={secret} failed")
            return _FakeResponse({"items": [{"id": "abc"}]})

        async def close(self):
            self.closed = True

    borrowed = _FakeSession()
    client = YouTubeDataClient(secret, session=borrowed)
    data = await client.fetch_video("abcdefghijk")
    assert data == {"items": [{"id": "abc"}]}
    assert borrowed.calls[0][1]["key"] == secret
    await client.close()
    assert not borrowed.closed

    owned = _FakeSession(fail=True)
    monkeypatch.setattr(aiohttp, "ClientSession", lambda: owned)
    client2 = YouTubeDataClient(secret)
    with pytest.raises(RuntimeError) as exc_info:
        await client2.fetch_playlist_items("PL123", page_token="tok")
    assert secret not in str(exc_info.value)
    await client2.close()
    assert owned.closed
