"""rate-limit responses with optional reason phrases."""

from unittest.mock import MagicMock, Mock, patch

import pytest
from aiohttp import ClientResponse

from runpod.http_client import TooManyRequests
from runpod.serverless.modules import rp_job


@pytest.mark.parametrize("handler", [rp_job.get_job, rp_job.get_stop_signals])
@pytest.mark.parametrize("reason", [None, "", "Too Many Requests"])
async def test_429_preserves_retry_exception(handler, reason):
    response = Mock(ClientResponse)
    response.status = 429
    response.reason = reason
    response.history = ()
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = response

    with patch.object(rp_job, "JOB_GET_URL", "https://example.test/job-take/worker"):
        with pytest.raises(TooManyRequests) as raised:
            await handler(session)

    assert raised.value.status == 429
    assert raised.value.message == (reason or "")
    response.raise_for_status.assert_not_called()
    session.get.return_value.__aexit__.assert_awaited_once()
