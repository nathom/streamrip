import os
import shutil
from unittest.mock import AsyncMock, MagicMock

import pytest
from util import arun

import streamrip.db as db
from streamrip.client.downloadable import Downloadable
from streamrip.client.qobuz import QobuzClient
from streamrip.config import Config
from streamrip.media.track import PendingSingle, Track
from streamrip.metadata import AlbumInfo, AlbumMetadata, Covers, TrackInfo, TrackMetadata


@pytest.mark.skipif(
    "QOBUZ_EMAIL" not in os.environ, reason="Qobuz credentials not found in env."
)
def test_pending_resolve(qobuz_client: QobuzClient):
    qobuz_client.config.session.downloads.folder = "./tests"
    p = PendingSingle(
        "19512574",
        qobuz_client,
        qobuz_client.config,
        db.Database(db.Dummy(), db.Dummy()),
    )
    t = arun(p.resolve())
    dir = "tests/tests/Fleetwood Mac - Rumours (1977) [FLAC] [24B-96kHz]"
    assert os.path.isdir(dir)
    assert os.path.isfile(os.path.join(dir, "cover.jpg"))
    assert os.path.isfile(t.cover_path)
    assert isinstance(t, Track)
    assert isinstance(t.downloadable, Downloadable)
    assert t.cover_path is not None
    shutil.rmtree(dir)


def _make_test_track(tmp_path, failing_qualities: set[int]):
    cfg = Config.defaults()
    cfg.session.cli.progress_bars = False
    cfg.session.downloads.folder = str(tmp_path)

    album = AlbumMetadata(
        info=AlbumInfo(id="alb1", quality=4, container="FLAC"),
        album="Test Album",
        albumartist="Test Artist",
        year="2026",
        genre=["Jazz"],
        covers=Covers(),
        tracktotal=1,
    )
    meta = TrackMetadata(
        info=TrackInfo(id="trk1", quality=4),
        title="You Are Too Beautiful",
        album=album,
        artist="Test Artist",
        tracknumber=1,
        discnumber=1,
        composer=None,
    )

    def make_downloadable(quality: int):
        dl = MagicMock(spec=Downloadable)
        dl.source = "qobuz"
        dl.extension = "flac" if quality > 1 else "mp3"
        dl.size = AsyncMock(return_value=1024)

        async def _download(path, callback):
            if quality in failing_qualities:
                with open(path, "wb") as f:
                    f.write(b"f")
                raise ConnectionError("IncompleteRead(1 bytes read)")
            with open(path, "wb") as f:
                f.write(b"fLaC" + b"\x00" * 1020)

        dl.download = AsyncMock(side_effect=_download)
        return dl

    client = MagicMock()
    client.get_downloadable = AsyncMock(
        side_effect=lambda item_id, q: make_downloadable(q)
    )
    database = MagicMock()
    track = Track(
        meta=meta,
        downloadable=make_downloadable(4),
        config=cfg,
        folder=str(tmp_path),
        cover_path=None,
        db=database,
        client=client,
        quality=4,
    )
    return track, client, database


def test_track_download_fallback_on_stream_error(tmp_path):
    track, client, database = _make_test_track(tmp_path, failing_qualities={4, 3})

    arun(track.preprocess())
    arun(track.download())

    assert track.quality == 2
    assert os.path.isfile(track.download_path)
    assert os.path.getsize(track.download_path) == 1024
    database.set_failed.assert_not_called()
    assert [call.args[1] for call in client.get_downloadable.call_args_list] == [4, 3, 2]


def test_track_download_marks_failed_when_all_qualities_fail(tmp_path):
    track, client, database = _make_test_track(tmp_path, failing_qualities={4, 3, 2, 1})

    arun(track.preprocess())
    arun(track.download())

    assert not os.path.exists(track.download_path)
    database.set_failed.assert_called_once_with("qobuz", "track", "trk1")
    assert [call.args[1] for call in client.get_downloadable.call_args_list] == [4, 3, 2, 1]
