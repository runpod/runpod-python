"""
Test rp_http.py module.
"""

# pylint: disable=too-few-public-methods

import asyncio
import gc
import json
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from runpod.serverless.modules import rp_http

STALL_TIMEOUT_SECONDS = 0.1


class MockRequestInfo:
    """Mock aiohttp.RequestInfo class."""

    def __init__(self, *args, **kwargs):
        del args, kwargs
        self.url = "http://test_url"
        self.method = "POST"
        self.headers = {"Content-Type": "application/json"}
        self.real_url = "http://test_url"

    real_url = "http://test_url"


class TestHTTP(unittest.IsolatedAsyncioTestCase):
    """Test HTTP module."""

    async def asyncSetUp(self) -> None:
        self.job = {"id": "test_id"}
        self.job_data = {"output": "test_output"}

    async def asyncTearDown(self) -> None:
        gc.collect()

    async def test_send_result(self):
        """
        Test send_result function.
        """
        with patch("runpod.serverless.modules.rp_http.log") as mock_log, patch(
            "runpod.serverless.modules.rp_http.RetryClient"
        ) as mock_retry:

            mock_retry.return_value.post.return_value = AsyncMock()
            mock_retry.return_value.post.return_value.__aenter__.return_value.text.return_value = (
                "response text"  # pylint: disable=line-too-long
            )

            send_return_local = await rp_http.send_result(
                AsyncMock(), self.job_data, self.job
            )

            assert send_return_local is None
            assert mock_log.debug.call_count == 1
            assert mock_log.error.call_count == 0
            assert mock_log.info.call_count == 1

            mock_retry.return_value.post.assert_called_with(
                "JOB_DONE_URL" + "&isStream=false",
                data=str(json.dumps(self.job_data, ensure_ascii=False)),
                headers={
                    "charset": "utf-8",
                    "X-Request-ID": "test_id",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                raise_for_status=True,
            )

    async def test_send_result_client_response_error(self):
        """
        Test send_result function with ClientResponseError.
        """

        def mock_request_info_init(self, *args, **kwargs):
            """
            Mock aiohttp.RequestInfo.__init__ method.
            """
            del args, kwargs
            self.url = "http://test_url"
            self.method = "POST"
            self.headers = {"Content-Type": "application/json"}
            self.real_url = "http://test_url"

        with patch("runpod.serverless.modules.rp_http.log") as mock_log, patch(
            "runpod.serverless.modules.rp_http.RetryClient"
        ) as mock_retry, patch.object(
            aiohttp.RequestInfo, "__init__", mock_request_info_init
        ):

            mock_retry.side_effect = aiohttp.ClientResponseError(
                request_info=MockRequestInfo,
                history=None,
                status=500,
                message="Error message",
            )

            send_return_local = await rp_http.send_result(
                AsyncMock(), self.job_data, self.job
            )

            assert send_return_local is None
            assert mock_log.debug.call_count == 0
            assert mock_log.error.call_count == 1
            assert mock_log.info.call_count == 1

    async def test_send_result_type_error(self):
        """
        Test send_result function with TypeError.
        """
        with patch("runpod.serverless.modules.rp_http.log") as mock_log, patch(
            "runpod.serverless.modules.rp_http.json.dumps"
        ) as mock_dumps, patch(
            "runpod.serverless.modules.rp_http.RetryClient"
        ) as mock_retry:

            mock_dumps.side_effect = TypeError("Forced exception")

            async with aiohttp.ClientSession() as session:
                send_return_local = await rp_http.send_result(
                    session, self.job_data, self.job
                )

            assert send_return_local is None
            assert mock_log.debug.call_count == 0
            assert mock_log.error.call_count == 1
            assert mock_log.info.call_count == 1
            assert mock_retry.return_value.post.call_count == 0
            mock_log.error.assert_called_with(
                "Error while returning job result. | Forced exception", "test_id"
            )  # pylint: disable=line-too-long

    async def test_progress_update_not_serializable(self):
        """
        A progress update that cannot be serialized is dropped and never
        posted to the job done URL.
        """
        for value in (float("nan"), object()):
            with (
                self.subTest(value=value),
                patch("runpod.serverless.modules.rp_http.log") as mock_log,
                patch("runpod.serverless.modules.rp_http.RetryClient") as mock_retry,
            ):

                job_data = {"status": "IN_PROGRESS", "output": value}

                await rp_http.send_result(AsyncMock(), job_data, self.job)

                assert mock_retry.return_value.post.call_count == 0
                assert mock_log.error.call_count == 1
                assert mock_log.info.call_count == 0

    async def test_send_result_not_serializable(self):
        """
        A final result that cannot be serialized still reports an error.
        """
        with patch("runpod.serverless.modules.rp_http.RetryClient") as mock_retry:
            mock_retry.return_value.post.return_value = AsyncMock()

            await rp_http.send_result(AsyncMock(), {"output": float("nan")}, self.job)

            _, kwargs = mock_retry.return_value.post.call_args
            assert "SerializationError" in kwargs["data"]

    async def test_stream_result(self):
        """
        Test stream_result function.
        """
        with patch("runpod.serverless.modules.rp_http.log") as mock_log, patch(
            "runpod.serverless.modules.rp_http.RetryClient"
        ) as mock_retry:

            mock_retry.return_value.post.return_value = AsyncMock()
            mock_retry.return_value.post.return_value.__aenter__.return_value.text.return_value = (
                "response text"  # pylint: disable=line-too-long
            )

            send_return_local = await rp_http.stream_result(
                AsyncMock(), self.job_data, self.job
            )

            assert send_return_local is None
            assert mock_log.debug.call_count == 1
            assert mock_log.error.call_count == 0
            assert mock_log.info.call_count == 0

            mock_retry.return_value.post.assert_called_with(
                "JOB_STREAM_URL" + "&isStream=false",
                data=str(json.dumps(self.job_data, ensure_ascii=False)),
                headers={
                    "charset": "utf-8",
                    "X-Request-ID": "test_id",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                raise_for_status=True,
            )


class TestTransmitAgainstLocalServer(unittest.IsolatedAsyncioTestCase):
    """Exercise result delivery over real sockets against a local server."""

    async def asyncSetUp(self) -> None:
        self.received = []
        self.drop_first_n = 0
        self.attempts = 0
        app = web.Application()
        app.router.add_post("/done", self._handler)
        self.server = TestServer(app)
        await self.server.start_server()
        self.url_template = str(self.server.make_url("/done?id=$ID"))

    async def asyncTearDown(self) -> None:
        await self.server.close()

    async def _handler(self, request):
        self.attempts += 1
        if self.attempts <= self.drop_first_n:
            request.transport.close()
            return web.Response(status=500)
        self.received.append(
            (request.headers.get("X-Request-ID"), await request.text())
        )
        return web.Response(text="ok")

    async def test_result_delivered_after_connection_error(self):
        """A dropped connection is retried instead of losing the result."""
        self.drop_first_n = 1
        with patch.object(rp_http, "JOB_DONE_URL", self.url_template):
            async with aiohttp.ClientSession() as session:
                await rp_http.send_result(session, {"output": "x"}, {"id": "job-1"})

        assert len(self.received) == 1
        assert self.received[0][0] == "job-1"

    async def test_request_id_not_left_on_shared_session(self):
        """The job id must not leak into other requests on the session."""
        with patch.object(rp_http, "JOB_DONE_URL", self.url_template):
            async with aiohttp.ClientSession() as session:
                await rp_http.send_result(session, {"output": "x"}, {"id": "job-1"})
                assert "X-Request-ID" not in session.headers

    async def test_concurrent_sends_carry_their_own_request_id(self):
        """Each concurrent send reports its own job id."""
        with patch.object(rp_http, "JOB_DONE_URL", self.url_template):
            async with aiohttp.ClientSession() as session:
                await asyncio.gather(
                    *(
                        rp_http.send_result(session, {"output": i}, {"id": f"job-{i}"})
                        for i in range(5)
                    )
                )

        pairs = sorted((rid, json.loads(body)["output"]) for rid, body in self.received)
        assert pairs == [(f"job-{i}", i) for i in range(5)]

    async def test_total_timeout_on_every_attempt_is_logged_not_raised(self):
        """A session timeout on the last retry is logged instead of escaping."""
        self.release = asyncio.Event()
        app = web.Application()

        async def stall(request):
            await self.release.wait()
            return web.Response(text="ok")

        app.router.add_post("/done", stall)
        stall_server = TestServer(app)
        await stall_server.start_server()
        url_template = str(stall_server.make_url("/done?id=$ID"))
        timeout = aiohttp.ClientTimeout(total=STALL_TIMEOUT_SECONDS)

        try:
            with (
                patch.object(rp_http, "JOB_DONE_URL", url_template),
                patch.object(rp_http, "log") as mock_log,
            ):
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    await rp_http.send_result(session, {"output": "x"}, {"id": "job-1"})
        finally:
            self.release.set()
            await stall_server.close()

        mock_log.error.assert_called_once()
        assert "Failed to return job results." in mock_log.error.call_args[0][0]


if __name__ == "__main__":
    unittest.main()
