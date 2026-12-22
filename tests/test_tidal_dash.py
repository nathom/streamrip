"""Synthetic Tidal DASH manifests and remuxing, not account captures."""

import base64
import struct
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from streamrip.client.tidal import TidalClient
from streamrip.config import Config
from streamrip.exceptions import NonStreamableError


def encoded(payload: bytes) -> str:
    return base64.b64encode(payload).decode()


def mpd(initialization: str, media: str, segments: int = 2) -> str:
    repeats = max(segments - 1, 0)
    return f"""<?xml version='1.0' encoding='UTF-8'?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
  <Period id="0">
    <AdaptationSet id="0" contentType="audio" mimeType="audio/mp4">
      <Representation id="FLAC_HIRES,44100,16" codecs="flac" bandwidth="1000000" audioSamplingRate="44100">
        <SegmentTemplate timescale="44100" initialization="{initialization}" media="{media}" startNumber="1">
          <SegmentTimeline><S d="44100" r="{repeats}"/></SegmentTimeline>
        </SegmentTemplate>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""


def dash_payload(manifest: str, **fields):
    return {
        "audioQuality": "LOSSLESS",
        "manifestMimeType": "application/dash+xml",
        "manifest": encoded(manifest.encode()),
        **fields,
    }


async def downloadable_for(session, payload, quality=2):
    config = Config.defaults()
    config.session.tidal.quality = quality
    client = TidalClient(config)
    client.session = session
    client._api_request = AsyncMock(return_value=payload)
    return await client.get_downloadable("123", quality), client


def ffprobe_audio(path: Path) -> str:
    return subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_name,sample_rate",
            "-of",
            "default=nw=1",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def fragmented_flac(tmp_path: Path) -> tuple[bytes, bytes]:
    source = tmp_path / "source.flac"
    fragmented = tmp_path / "fragmented.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.2",
            "-ar",
            "44100",
            "-c:a",
            "flac",
            str(source),
        ],
        check=True,
        timeout=10,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(source),
            "-c:a",
            "copy",
            "-movflags",
            "+frag_keyframe+empty_moov+default_base_moof",
            "-f",
            "mp4",
            str(fragmented),
        ],
        check=True,
        timeout=10,
    )
    data = fragmented.read_bytes()
    position = 0
    while position + 8 <= len(data):
        size, kind = struct.unpack(">I4s", data[position : position + 8])
        if size == 1:
            size = struct.unpack(">Q", data[position + 8 : position + 16])[0]
        if kind == b"moof":
            return data[:position], data[position:]
        if size == 0:
            break
        position += size
    raise AssertionError("fragmented MP4 fixture has no moof box")


async def test_dash_manifest_returns_segmented_descriptor():
    manifest = mpd("https://cdn.test/0.mp4", "https://cdn.test/$Number$.mp4")
    item, client = await downloadable_for(
        MagicMock(), dash_payload(manifest), quality=2
    )
    assert item.codec == "flac"
    assert item.extension == "flac"
    assert item.initialization == "https://cdn.test/0.mp4"
    assert item.media_template == "https://cdn.test/$Number$.mp4"
    assert item.start_number == 1
    assert item.segments_count == 2
    assert client._api_request.await_count == 1


async def test_dash_download_remuxes_segments_in_order(tmp_path):
    init, media = fragmented_flac(tmp_path)
    split = len(media) // 2
    bodies = {"/init": init, "/1": media[:split], "/2": media[split:]}
    seen = []

    async def handler(request):
        seen.append((request.method, request.path))
        body = bodies.get(request.path)
        if body is None:
            return web.Response(status=404)
        return web.Response(body=body)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    async with TestServer(app) as server:
        base = str(server.make_url("/")).rstrip("/")
        manifest = mpd(f"{base}/init", f"{base}/$Number$", segments=2)
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        destination = output_dir / "track.flac"
        progress = []
        async with aiohttp.ClientSession() as session:
            item, _ = await downloadable_for(session, dash_payload(manifest))
            await item.download(str(destination), progress.append)

    assert destination.read_bytes()[:4] == b"fLaC"
    codec = ffprobe_audio(destination)
    assert "codec_name=flac" in codec
    assert "sample_rate=44100" in codec
    assert sum(progress) == len(init) + len(media)
    assert set(seen) >= {("GET", "/init"), ("GET", "/1"), ("GET", "/2")}
    assert list(output_dir.iterdir()) == [destination]


async def test_dash_download_failure_preserves_destination_and_cleans(tmp_path):
    init, media = fragmented_flac(tmp_path)

    async def handler(request):
        if request.path == "/init":
            return web.Response(body=init)
        if request.path == "/1":
            return web.Response(body=media)
        return web.Response(status=503, text="outage")

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    async with TestServer(app) as server:
        base = str(server.make_url("/")).rstrip("/")
        manifest = mpd(f"{base}/init", f"{base}/$Number$", segments=2)
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        destination = output_dir / "track.flac"
        destination.write_bytes(b"existing audio")
        async with aiohttp.ClientSession() as session:
            item, _ = await downloadable_for(session, dash_payload(manifest))
            with pytest.raises(NonStreamableError):
                await item.download(str(destination), lambda _: None)

    assert destination.read_bytes() == b"existing audio"
    assert list(output_dir.iterdir()) == [destination]


async def test_dash_remux_failure_does_not_publish(tmp_path):
    async def handler(request):
        return web.Response(body=b"not an mp4")

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    async with TestServer(app) as server:
        base = str(server.make_url("/")).rstrip("/")
        manifest = mpd(f"{base}/init", f"{base}/$Number$", segments=1)
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        destination = output_dir / "track.flac"
        async with aiohttp.ClientSession() as session:
            item, _ = await downloadable_for(session, dash_payload(manifest))
            with pytest.raises(NonStreamableError):
                await item.download(str(destination), lambda _: None)

    assert list(output_dir.iterdir()) == []


@pytest.mark.parametrize(
    "manifest,reason",
    [
        (
            mpd("https://cdn.test/0.mp4", "https://cdn.test/$Time$.mp4"),
            "unsupported DASH manifest",
        ),
        (
            mpd("https://cdn.test/0.mp4", "https://cdn.test/$Number$.mp4").replace(
                "SegmentTimeline", "SegmentList"
            ),
            "unsupported DASH manifest",
        ),
        (
            mpd("https://cdn.test/0.mp4", "https://cdn.test/$Number$.mp4").replace(
                "<Representation",
                "<ContentProtection schemeIdUri='urn:mpeg:dash:mp4protection:2011'/>"
                "<Representation",
            ),
            "unsupported manifest protection",
        ),
        ("<MPD><", "invalid playback manifest"),
        (
            "<!DOCTYPE MPD [<!ENTITY x 'y'>]>"
            + mpd("https://listener/0", "https://listener/$Number$"),
            "invalid playback manifest",
        ),
        (
            mpd("file:///private/init.mp4", "https://cdn.test/$Number$.mp4"),
            "invalid playback manifest",
        ),
    ],
)
async def test_bad_dash_manifest_never_falls_back(manifest, reason):
    config = Config.defaults()
    config.session.tidal.quality = 2
    client = TidalClient(config)
    client.session = MagicMock()
    client._api_request = AsyncMock(
        return_value=dash_payload(manifest, userMessage="private-response")
    )

    with pytest.raises(NonStreamableError, match=reason) as exc:
        await client.get_downloadable("123", 2)

    assert client._api_request.await_count == 1
    assert "private-response" not in str(exc.value)
