"""A Tidal album that lists music videos must not turn them into tracks."""

import asyncio
from unittest.mock import AsyncMock

from streamrip.client.tidal import TidalClient


def _client(responses):
    client = object.__new__(TidalClient)
    client.logged_in = True

    async def fake(path, params=None, **kw):
        return responses[path]

    client._api_request = AsyncMock(side_effect=fake)
    return client


def _album(types):
    return {
        "albums/1": {"id": 1, "numberOfTracks": 2},
        "albums/1/items": {
            "items": [
                {"type": t, "item": {"id": 100 + i, "title": f"item {i}"}}
                for i, t in enumerate(types)
            ]
        },
    }


def test_videos_are_not_tracks():
    client = _client(_album(["track", "track", "video", "video"]))
    resp = asyncio.run(client.get_metadata("1", "album"))
    assert [t["id"] for t in resp["tracks"]] == [100, 101]


def test_an_album_without_videos_is_unchanged():
    client = _client(_album(["track", "track"]))
    resp = asyncio.run(client.get_metadata("1", "album"))
    assert [t["id"] for t in resp["tracks"]] == [100, 101]


def test_an_item_with_no_type_is_kept():
    responses = _album(["track"])
    del responses["albums/1/items"]["items"][0]["type"]
    client = _client(responses)
    resp = asyncio.run(client.get_metadata("1", "album"))
    assert [t["id"] for t in resp["tracks"]] == [100]
