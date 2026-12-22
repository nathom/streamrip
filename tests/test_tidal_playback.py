import base64
import json
from unittest.mock import AsyncMock, MagicMock

from streamrip.client.tidal import CLIENT_ID, QUALITY_MAP, TidalClient
from streamrip.config import Config


def encoded(payload: dict) -> str:
    return base64.b64encode(json.dumps(payload).encode()).decode()


def offer(**fields):
    manifest = {
        "urls": ["https://media.example/audio?signature=private"],
        "codecs": "flac",
        "encryptionType": "NONE",
        **fields,
    }
    return {
        "audioQuality": "LOSSLESS",
        "manifestMimeType": "application/vnd.tidal.bts",
        "manifest": encoded(manifest),
    }


def response(status, data):
    result = MagicMock(status=status)
    if status >= 400:
        result.raise_for_status.side_effect = RuntimeError("private")
    result.json = AsyncMock(return_value=data)
    return result


def queue(client, *responses):
    client.session.get.return_value.__aenter__.side_effect = responses


async def test_playback_request_uses_current_endpoint_and_headers():
    config = Config.defaults()
    config.session.tidal.quality = 2
    client = TidalClient(config)
    client.session = MagicMock(headers={})
    queue(client, response(200, offer()))

    result = await client.get_downloadable("123", 2)

    assert result.url == "https://media.example/audio?signature=private"
    call = client.session.get.call_args
    assert call.args[0] == "https://api.tidal.com/v1/tracks/123/playbackinfo"
    assert call.kwargs["headers"]["x-tidal-token"] == CLIENT_ID
    assert call.kwargs["params"]["audioquality"] == "LOSSLESS"
    assert call.kwargs["params"]["playbackmode"] == "STREAM"
    assert call.kwargs["params"]["assetpresentation"] == "FULL"


async def test_quality_map_uses_current_high_res_label():
    assert QUALITY_MAP[3] == "HI_RES_LOSSLESS"
    config = Config.defaults()
    config.session.tidal.quality = 3
    client = TidalClient(config)
    client.session = MagicMock(headers={})
    queue(
        client,
        response(200, {**offer(codecs="flac"), "audioQuality": "HI_RES_LOSSLESS"}),
    )

    await client.get_downloadable("123", 3)

    assert client.session.get.call_args.kwargs["params"]["audioquality"] == (
        "HI_RES_LOSSLESS"
    )
