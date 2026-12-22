"""Tidal track metadata must survive audioQuality values it has not seen.

HI_RES_LOSSLESS used to raise KeyError in TrackMetadata.from_tidal, which
failed every track in the album.
"""

from unittest.mock import MagicMock

import pytest

from streamrip.metadata.track import TrackMetadata


def _track(quality):
    return {
        "id": 1,
        "title": "t",
        "isrc": "X",
        "trackNumber": 1,
        "artists": [{"name": "a"}],
        "audioQuality": quality,
    }


@pytest.mark.parametrize(
    "quality, expected, bit_depth",
    [
        ("LOW", 0, None),
        ("HIGH", 1, None),
        ("LOSSLESS", 2, 16),
        ("HI_RES", 3, 24),
        ("HI_RES_LOSSLESS", 3, 24),
        ("SOMETHING_NEW", 2, 16),
    ],
)
def test_from_tidal_quality(quality, expected, bit_depth):
    meta = TrackMetadata.from_tidal(MagicMock(), _track(quality))
    assert meta.info.quality == expected
    assert meta.info.bit_depth == bit_depth
