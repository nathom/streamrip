"""Tests for the `retry_lower_quality` option / `--retry-lower-quality` flag."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from util import arun

import streamrip.media.track as track_module
from streamrip.media.track import Track


class FakeDownloadable:
    """Writes a file on download; a broken one writes nothing and raises,
    like a stream whose connection is closed right after the headers."""

    def __init__(self, size: int, broken: bool, extension: str = "flac"):
        self._size = size
        self.broken = broken
        self.extension = extension
        self.source = "qobuz"
        self.downloads = 0

    async def size(self) -> int:
        return self._size

    async def download(self, path: str, callback):
        self.downloads += 1
        with open(path, "wb") as f:  # noqa: ASYNC230
            if self.broken:
                raise ConnectionError("Connection broken: IncompleteRead")
            f.write(b"\0" * self._size)
        callback(self._size)


def make_config(retry_lower_quality: bool):
    return SimpleNamespace(
        session=SimpleNamespace(
            downloads=SimpleNamespace(
                concurrency=True,
                max_connections=6,
                retry_lower_quality=retry_lower_quality,
            ),
            cli=SimpleNamespace(progress_bars=False),
            conversion=SimpleNamespace(enabled=False),
            filepaths=SimpleNamespace(
                track_format="{tracknumber}. {title}",
                restrict_characters=False,
                truncate_to=0,
            ),
        )
    )


def make_track(tmp_path, downloadable, client, retry_lower_quality, quality=3):
    meta = SimpleNamespace(
        title="Sarniezz",
        tracknumber=3,
        info=SimpleNamespace(id="392210562"),
        format_track_path=lambda fmt: "03. Sarniezz",
    )
    db = MagicMock()
    track = Track(
        meta,
        downloadable,
        make_config(retry_lower_quality),
        str(tmp_path),
        None,
        db,
        client=client,
        item_id="392210562",
        quality=quality,
    )
    arun(track.preprocess())
    return track


def make_client(by_quality: dict):
    client = MagicMock()
    client.source = "qobuz"
    client.get_downloadable = AsyncMock(
        side_effect=lambda item_id, q: by_quality[q],
    )
    return client


def test_falls_back_to_lower_quality_when_enabled(tmp_path):
    broken = FakeDownloadable(size=100, broken=True)
    # Quality 3 is not offered, so the API serves the same (broken) file
    same_file = FakeDownloadable(size=100, broken=True)
    working = FakeDownloadable(size=50, broken=False)
    client = make_client({3: same_file, 2: working})

    track = make_track(tmp_path, broken, client, True, quality=4)
    arun(track.download())

    assert [c.args for c in client.get_downloadable.call_args_list] == [
        ("392210562", 3),
        ("392210562", 2),
    ]
    assert same_file.downloads == 0, "same file that failed must not be retried"
    assert track.downloadable is working
    assert not track.failed
    assert os.path.getsize(track.download_path) == 50
    track.db.set_failed.assert_not_called()


def test_fallback_updates_extension(tmp_path):
    broken = FakeDownloadable(size=100, broken=True)
    mp3 = FakeDownloadable(size=10, broken=False, extension="mp3")
    client = make_client({1: mp3})

    track = make_track(tmp_path, broken, client, True, quality=2)
    arun(track.download())

    assert track.download_path.endswith("03. Sarniezz.mp3")
    assert os.path.isfile(track.download_path)
    assert not os.path.exists(os.path.join(tmp_path, "03. Sarniezz.flac"))


def test_no_fallback_when_disabled(tmp_path, monkeypatch):
    broken = FakeDownloadable(size=100, broken=True)
    client = make_client({2: FakeDownloadable(50, False)})
    tag_file = AsyncMock()
    monkeypatch.setattr(track_module, "tag_file", tag_file)

    track = make_track(tmp_path, broken, client, False)
    arun(track.download())
    arun(track.postprocess())

    client.get_downloadable.assert_not_called()
    assert broken.downloads == 2  # first attempt + retry, as before
    assert track.failed
    assert not os.path.exists(track.download_path), "empty file must be removed"
    track.db.set_failed.assert_called_once_with("qobuz", "track", "392210562")
    tag_file.assert_not_called()
    track.db.set_downloaded.assert_not_called()


def test_all_qualities_fail(tmp_path):
    broken = FakeDownloadable(size=100, broken=True)
    client = make_client(
        {2: FakeDownloadable(60, True), 1: FakeDownloadable(20, True, "mp3")}
    )

    track = make_track(tmp_path, broken, client, True)
    arun(track.download())

    assert track.failed
    assert not os.path.exists(track.download_path)
    track.db.set_failed.assert_called_once()


@pytest.mark.parametrize("enabled", [True, False])
def test_successful_download_never_queries_other_qualities(tmp_path, enabled):
    ok = FakeDownloadable(size=100, broken=False)
    client = make_client({})

    track = make_track(tmp_path, ok, client, enabled)
    arun(track.download())

    client.get_downloadable.assert_not_called()
    assert ok.downloads == 1
    assert not track.failed
