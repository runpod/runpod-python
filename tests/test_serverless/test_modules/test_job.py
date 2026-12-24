"""
Test Serverless Job Module
"""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from aiohttp import ClientResponse, ClientResponseError
from aiohttp.test_utils import make_mocked_coro

from runpod.http_client import TooManyRequests
from runpod.serverless.modules import rp_job


class TestJob(IsolatedAsyncioTestCase):
    """Tests for the get_job function."""

    async def test_get_job_200(self):
        """Tests the get_job function with a valid 200 response."""
        # Mock the 200 response
        response = Mock(ClientResponse)
        response.status = 200
        response.content_type = "application/json"
        response.content_length = 50
        response.json = make_mocked_coro(
            return_value={"id": "123", "input": {"number": 1}}
        )

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", "http://mock.url"
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            job = await rp_job.get_job(mock_session)
            # Assertions for the success case
            self.assertEqual(job, [{"id": "123", "input": {"number": 1}}])

    async def test_get_job_204(self):
        """Tests the get_job function with a 204 response."""
        # Mock 204 No Content response
        response = Mock(ClientResponse)
        response.status = 204
        response.content_type = "application/json"
        response.content_length = 0

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", "http://mock.url"
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            job = await rp_job.get_job(mock_session)
            self.assertIsNone(job)
            self.assertEqual(mock_session.get.call_count, 1)

    async def test_get_job_400(self):
        """Tests the get_job function with a 400 response."""
        # Mock 400 response
        response = Mock(ClientResponse)
        response.status = 400

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", "http://mock.url"
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            job = await rp_job.get_job(mock_session)
            self.assertIsNone(job)

    async def test_get_job_429(self):
        """Tests the get_job function with a 429 response."""
        response = Mock(ClientResponse)
        response.raise_for_status.side_effect = TooManyRequests(
            request_info=None,
            history=(),
            status=429,
        )

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", "http://mock.url"
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            with self.assertRaises(ClientResponseError):
                await rp_job.get_job(mock_session)

    async def test_get_job_500(self):
        """Tests the get_job function with a 500 response."""
        # Mock 500 response
        response = Mock(ClientResponse)
        response.status = 500
        response.raise_for_status.side_effect = ClientResponseError(
            request_info=None,  # Not needed for the test
            history=(),  # Not needed for the test
            status=500,
        )
        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", "http://mock.url"
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            with self.assertRaises(ClientResponseError) as raised:
                await rp_job.get_job(mock_session)

        # A 500 is a plain server error, not the 429 rate-limit subclass.
        self.assertIs(type(raised.exception), ClientResponseError)
        self.assertEqual(raised.exception.status, 500)

    async def test_get_job_no_id(self):
        """Tests the get_job function with a 200 response but no 'id' field."""
        response = Mock(ClientResponse)
        response.status = 200
        response.content_type = "application/json"
        response.content_length = 50
        response.json = make_mocked_coro(return_value={"input": "foobar"})

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", "http://mock.url"
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            with self.assertRaises(Exception) as context:
                await rp_job.get_job(mock_session)
            self.assertEqual(str(context.exception), "Job has missing field(s): id.")

    async def _get_job_returning(self, payload):
        response = Mock(ClientResponse)
        response.status = 200
        response.content_type = "application/json"
        response.content_length = 50
        response.json = make_mocked_coro(return_value=payload)

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", "http://mock.url"
        ), patch("runpod.serverless.modules.rp_job.log") as mock_log:
            mock_session.get.return_value.__aenter__.return_value = response
            jobs = await rp_job.get_job(mock_session)
        return jobs, mock_log

    async def test_get_job_without_input_runs_with_empty_input(self):
        """The job queue drops an empty input; the job must still run, not be lost."""
        jobs, mock_log = await self._get_job_returning({"id": "job-1"})

        self.assertEqual(jobs, [{"id": "job-1", "input": {}}])
        mock_log.warn.assert_called_once()
        self.assertEqual(mock_log.warn.call_args.args[1], "job-1")

    async def test_get_job_batch_without_input_runs_with_empty_input(self):
        jobs, mock_log = await self._get_job_returning(
            [{"id": "job-1"}, {"id": "job-2", "input": {"x": 1}}]
        )

        self.assertEqual(
            jobs, [{"id": "job-1", "input": {}}, {"id": "job-2", "input": {"x": 1}}]
        )
        mock_log.warn.assert_called_once()

    async def test_get_job_with_empty_input_is_unchanged(self):
        jobs, mock_log = await self._get_job_returning({"id": "job-1", "input": {}})

        self.assertEqual(jobs, [{"id": "job-1", "input": {}}])
        mock_log.warn.assert_not_called()

    async def test_get_job_invalid_content_type(self):
        """Tests the get_job function with an invalid content type."""
        response = Mock(ClientResponse)
        response.status = 200
        response.content_type = "text/html"  # Invalid content type
        response.content_length = 50

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", "http://mock.url"
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            job = await rp_job.get_job(mock_session)
            self.assertIsNone(job)

    async def test_get_job_empty_content(self):
        """Tests the get_job function with an empty content response."""
        response = Mock(ClientResponse)
        response.status = 200
        response.content_type = "application/json"
        response.content_length = 0  # No content to parse

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", "http://mock.url"
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            job = await rp_job.get_job(mock_session)
            self.assertIsNone(job)

    async def test_get_job_exception(self):
        """Tests the get_job function with a raised exception."""
        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", "http://mock.url"
        ):
            mock_session.get.return_value.__aenter__.side_effect = Exception("Unexpected error")
            with self.assertRaises(Exception) as context:
                await rp_job.get_job(mock_session)
            self.assertEqual(str(context.exception), "Unexpected error")


class TestGetStopSignals(IsolatedAsyncioTestCase):
    """Tests for the get_stop_signals function."""

    STOP_TAKE_URL = "http://mock.url/v2/ep/job-take/pod?gpu=x"

    def test_job_stop_url_derived_from_job_take(self):
        with patch("runpod.serverless.modules.rp_job.JOB_GET_URL", self.STOP_TAKE_URL):
            assert (
                rp_job._job_stop_url() == "http://mock.url/v2/ep/job-stop/pod?gpu=x"
            )

    def test_job_stop_url_none_when_not_job_take(self):
        with patch("runpod.serverless.modules.rp_job.JOB_GET_URL", "http://mock.url/other"):
            assert rp_job._job_stop_url() is None

    async def test_get_stop_signals_200(self):
        response = Mock(ClientResponse)
        response.status = 200
        response.content_type = "application/json"
        response.json = make_mocked_coro(return_value={"jobsToStop": ["a", "b", 5]})

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", self.STOP_TAKE_URL
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            result = await rp_job.get_stop_signals(mock_session)
            self.assertEqual(result, ["a", "b"])

    async def test_get_stop_signals_204(self):
        response = Mock(ClientResponse)
        response.status = 204

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", self.STOP_TAKE_URL
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            result = await rp_job.get_stop_signals(mock_session)
            self.assertEqual(result, [])

    async def test_get_stop_signals_429(self):
        response = Mock(ClientResponse)
        response.status = 429

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", self.STOP_TAKE_URL
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            with self.assertRaises(TooManyRequests):
                await rp_job.get_stop_signals(mock_session)

    async def test_get_stop_signals_no_url(self):
        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", "http://mock.url/other"
        ):
            result = await rp_job.get_stop_signals(mock_session)
            self.assertEqual(result, [])
            mock_session.get.assert_not_called()

    async def test_get_stop_signals_non_dict_payload(self):
        response = Mock(ClientResponse)
        response.status = 200
        response.content_type = "application/json"
        response.json = make_mocked_coro(return_value=["not", "a", "dict"])

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", self.STOP_TAKE_URL
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            result = await rp_job.get_stop_signals(mock_session)
            self.assertEqual(result, [])

    async def test_get_stop_signals_jobs_to_stop_not_list(self):
        response = Mock(ClientResponse)
        response.status = 200
        response.content_type = "application/json"
        response.json = make_mocked_coro(return_value={"jobsToStop": None})

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", self.STOP_TAKE_URL
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            result = await rp_job.get_stop_signals(mock_session)
            self.assertEqual(result, [])

    async def test_get_stop_signals_invalid_content_type(self):
        response = Mock(ClientResponse)
        response.status = 200
        response.content_type = "text/html"

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", self.STOP_TAKE_URL
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            result = await rp_job.get_stop_signals(mock_session)
            self.assertEqual(result, [])

    async def test_get_stop_signals_parse_failure(self):
        response = Mock(ClientResponse)
        response.status = 200
        response.content_type = "application/json"
        response.json = make_mocked_coro(raise_exception=ValueError("bad json"))

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", self.STOP_TAKE_URL
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            result = await rp_job.get_stop_signals(mock_session)
            self.assertEqual(result, [])

    async def test_get_stop_signals_server_error_raises(self):
        response = Mock(ClientResponse)
        response.status = 500
        response.raise_for_status.side_effect = ClientResponseError(
            Mock(), (), status=500, message="server error"
        )

        with patch("aiohttp.ClientSession") as mock_session, patch(
            "runpod.serverless.modules.rp_job.JOB_GET_URL", self.STOP_TAKE_URL
        ):
            mock_session.get.return_value.__aenter__.return_value = response
            with self.assertRaises(ClientResponseError):
                await rp_job.get_stop_signals(mock_session)


class TestRunJob(IsolatedAsyncioTestCase):
    """Tests the run_job function"""

    async def asyncSetUp(self) -> None:
        self.sample_job = {
            "id": "123",
            "input": {
                "test_input": None,
            },
        }

    async def test_simple_job(self):
        """
        Tests the run_job function
        """
        mock_handler = Mock()

        mock_handler.return_value = "test"
        job_result = await rp_job.run_job(mock_handler, self.sample_job)
        assert job_result == {"output": "test"}

        mock_handler.return_value = ["test1", "test2"]
        job_result_list = await rp_job.run_job(mock_handler, self.sample_job)
        assert job_result_list == {"output": ["test1", "test2"]}

        mock_handler.return_value = 123
        job_result_int = await rp_job.run_job(mock_handler, self.sample_job)
        assert job_result_int == {"output": 123}

    async def test_oversized_output_still_succeeds(self):
        """
        A return body over the size limit triggers a tip but does not fail the job.
        """
        mock_handler = Mock()
        mock_handler.return_value = "a" * 21_000_000

        with patch("builtins.print") as mock_print:
            job_result = await rp_job.run_job(mock_handler, self.sample_job)

        assert job_result == {"output": "a" * 21_000_000}
        assert any("TIP" in str(call.args[0]) for call in mock_print.call_args_list)

    async def test_job_with_errors(self):
        """
        Tests the run_job function with errors
        """
        mock_handler = Mock()
        mock_handler.return_value = {"error": "test"}

        job_result = await rp_job.run_job(mock_handler, self.sample_job)

        assert job_result == {"error": "test"}

    async def test_job_with_raised_exception(self):
        """
        Tests the run_job function with a raised exception
        """
        mock_handler = Mock()
        mock_handler.side_effect = Exception

        job_result = await rp_job.run_job(mock_handler, self.sample_job)

        assert "error" in job_result

    async def test_job_with_refresh_worker(self):
        """
        Tests the run_job function with refresh_worker
        """
        mock_handler = Mock()
        mock_handler.return_value = {"refresh_worker": True}

        job_result = await rp_job.run_job(mock_handler, self.sample_job)

        assert job_result["stopPod"] is True

    async def test_job_bool_output(self):
        """
        Tests the run_job function with a boolean output
        """
        mock_handler = Mock()
        mock_handler.return_value = True

        job_result = await rp_job.run_job(mock_handler, self.sample_job)

        assert job_result == {"output": True}

    async def test_job_with_exception(self):
        """
        Tests the run_job function with an exception
        """
        mock_handler = Mock()
        mock_handler.side_effect = Exception

        job_result = await rp_job.run_job(mock_handler, self.sample_job)

        assert "error" in job_result
        assert "output" not in job_result


class TestRunJobGenerator(IsolatedAsyncioTestCase):
    """Tests the run_job_generator function"""

    def handler_gen_success(self, job):  # pylint: disable=unused-argument
        """
        Test handler that returns a generator.
        """
        yield "partial_output_1"
        yield "partial_output_2"

    async def handler_async_gen_success(self, job):  # pylint: disable=unused-argument
        """
        Test handler that returns an async generator.
        """
        yield "partial_output_1"
        yield "partial_output_2"

    def handler_fail(self, job):
        """
        Test handler that raises an exception.
        """
        raise Exception("Test Exception")  # pylint: disable=broad-exception-raised

    async def test_run_job_generator_success(self):
        """
        Tests the run_job_generator function with a successful generator
        """
        handler = self.handler_gen_success
        job = {"id": "123"}

        with patch(
            "runpod.serverless.modules.rp_job.log", new_callable=Mock
        ) as mock_log:
            result = [i async for i in rp_job.run_job_generator(handler, job)]

        assert result == [
            {"output": "partial_output_1"},
            {"output": "partial_output_2"},
        ]
        assert mock_log.error.call_count == 0
        assert mock_log.info.call_count == 1
        mock_log.info.assert_called_with("Finished running generator.", "123")

    async def test_run_job_generator_success_async(self):
        """
        Tests the run_job_generator function with a successful generator
        """
        handler = self.handler_async_gen_success
        job = {"id": "123"}

        with patch(
            "runpod.serverless.modules.rp_job.log", new_callable=Mock
        ) as mock_log:
            result = [i async for i in rp_job.run_job_generator(handler, job)]

        assert result == [
            {"output": "partial_output_1"},
            {"output": "partial_output_2"},
        ]
        assert mock_log.error.call_count == 0
        assert mock_log.info.call_count == 1
        mock_log.info.assert_called_with("Finished running generator.", "123")

    async def test_run_job_generator_exception(self):
        """
        Tests the run_job_generator function with an exception
        """
        handler = self.handler_fail
        job = {"id": "123"}

        with patch(
            "runpod.serverless.modules.rp_job.log", new_callable=Mock
        ) as mock_log:
            result = [i async for i in rp_job.run_job_generator(handler, job)]

        assert len(result) == 1
        assert "error" in result[0]
        assert mock_log.error.call_count == 1
        assert mock_log.info.call_count == 1
        mock_log.info.assert_called_with("Finished running generator.", "123")


class TestHandleJobStreamError(IsolatedAsyncioTestCase):
    """Tests that generator errors are streamed to the client. (Fixes #397)"""

    @staticmethod
    async def _noop(*args, **kwargs):
        pass

    async def test_error_is_streamed_before_break(self):
        """When a generator yields an error, stream_result must be called with it."""

        def error_gen(job):
            yield "chunk_1"
            yield {"error": "GPU OOM"}

        config = {"handler": error_gen}
        job = {"id": "test-123"}
        session = Mock()

        stream_calls = []

        async def capture_stream(*args, **kwargs):
            stream_calls.append(args)

        with patch(
            "runpod.serverless.modules.rp_job.stream_result", side_effect=capture_stream,
        ), patch(
            "runpod.serverless.modules.rp_job.send_result", side_effect=self._noop,
        ), patch(
            "runpod.serverless.modules.rp_job.log", new_callable=Mock
        ):
            await rp_job.handle_job(session, config, job)

        # stream_result should be called twice: once for "chunk_1", once for the error
        assert len(stream_calls) == 2
        streamed_payload = stream_calls[1][1]  # second call, second positional arg
        assert "error" in streamed_payload

    async def test_nested_error_preserves_extra_fields(self):
        """Extra fields like refresh_worker should survive error extraction."""

        def error_gen(job):
            yield {"error": "bad things", "context": "step 47", "refresh_worker": True}

        config = {"handler": error_gen}
        job = {"id": "test-456"}
        session = Mock()

        stream_calls = []

        async def capture_stream(*args, **kwargs):
            stream_calls.append(args)

        with patch(
            "runpod.serverless.modules.rp_job.stream_result", side_effect=capture_stream,
        ), patch(
            "runpod.serverless.modules.rp_job.send_result", side_effect=self._noop,
        ), patch(
            "runpod.serverless.modules.rp_job.log", new_callable=Mock
        ):
            await rp_job.handle_job(session, config, job)

        assert len(stream_calls) == 1
        streamed_payload = stream_calls[0][1]
        assert streamed_payload["error"] == "bad things"
        assert streamed_payload["context"] == "step 47"
        assert streamed_payload["refresh_worker"] is True

