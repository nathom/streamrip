import logging
from unittest.mock import MagicMock

import pytest

from streamrip.client.tidal import TidalClient
from streamrip.exceptions import NonStreamableError


class _Response:
    status = 404

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def get(self, *args, **kwargs):
        return _Response()


@pytest.mark.asyncio
async def test_api_request_404_raises_non_streamable_and_logs_cleanly(caplog):
    config = MagicMock()
    config.session.downloads.requests_per_minute = -1
    client = TidalClient(config)
    client.session = _Session()

    with caplog.at_level(logging.WARNING):
        with pytest.raises(NonStreamableError):
            await client._api_request("albums/1")

    # Formatting the record must not raise (it did: "not all arguments converted").
    for record in caplog.records:
        record.getMessage()
