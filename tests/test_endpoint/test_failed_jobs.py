"""a job that ends in a non-COMPLETED final state raises JobError."""

from unittest.mock import AsyncMock, Mock, patch

import pytest
import requests
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.exceptions import ReadTimeoutError

import runpod
from runpod.endpoint.asyncio.asyncio_runner import Job as AsyncJob
from runpod.endpoint.runner import Endpoint, Job
from runpod.error import JobError

UNSUCCESSFUL_FINAL_STATES = ["FAILED", "TIMED_OUT", "CANCELLED"]


@pytest.fixture
def endpoint():
    runpod.api_key = "MOCK_API_KEY"
    return Endpoint("ENDPOINT_ID")


@pytest.mark.parametrize("status", UNSUCCESSFUL_FINAL_STATES)
def test_run_sync_raises_with_status_and_error(endpoint, status):
    response = {"id": "job-1", "status": status, "error": "handler blew up"}

    with patch.object(runpod.endpoint.runner.RunPodClient, "_request") as request:
        request.return_value = response
        with pytest.raises(JobError) as caught:
            endpoint.run_sync({"prompt": "hi"})

    assert caught.value.job_id == "job-1"
    assert caught.value.status == status
    assert caught.value.error == "handler blew up"
    assert "handler blew up" in str(caught.value)


def test_run_sync_raises_when_polled_job_fails(endpoint):
    responses = [
        {"id": "job-1", "status": "IN_QUEUE"},
        {"id": "job-1", "status": "FAILED", "error": "out of memory"},
    ]

    with (
        patch.object(
            runpod.endpoint.runner.RunPodClient, "_request", side_effect=responses
        ),
        patch("runpod.endpoint.runner.time.sleep"),
    ):
        with pytest.raises(JobError, match="out of memory"):
            endpoint.run_sync({"prompt": "hi"}, timeout=5)


def test_run_sync_still_returns_none_output_of_a_completed_job(endpoint):
    with patch.object(runpod.endpoint.runner.RunPodClient, "_request") as request:
        request.return_value = {"id": "job-1", "status": "COMPLETED"}
        assert endpoint.run_sync({"prompt": "hi"}) is None


def test_job_output_raises_on_every_call_after_failure():
    client = Mock()
    client.get.return_value = {"status": "FAILED", "error": "bad input"}
    job = Job("ENDPOINT_ID", "job-1", client)

    for _ in range(2):
        with pytest.raises(JobError, match="bad input"):
            job.output()


def test_job_error_without_error_field_still_names_the_status():
    client = Mock()
    client.get.return_value = {"status": "TIMED_OUT"}
    job = Job("ENDPOINT_ID", "job-1", client)

    with pytest.raises(JobError, match="TIMED_OUT") as caught:
        job.output()

    assert caught.value.error is None


async def test_async_job_output_raises_on_failure():
    response = AsyncMock()
    response.json.return_value = {"status": "FAILED", "error": "bad input"}
    session = AsyncMock()
    session.get.return_value = response
    job = AsyncJob("ENDPOINT_ID", "job-1", session, headers={})

    with pytest.raises(JobError, match="bad input") as caught:
        await job.output(timeout=3)

    assert caught.value.status == "FAILED"


MAX_POLLS_BEFORE_GIVING_UP = 5


def _cancelled_stream_responses():
    """Yield one chunk, then CANCELLED forever; fail if the caller never stops."""
    yield {"status": "IN_PROGRESS", "stream": [{"output": "partial"}]}
    for _ in range(MAX_POLLS_BEFORE_GIVING_UP):
        yield {"status": "CANCELLED", "stream": []}
    raise AssertionError("stream() kept polling a cancelled job")


def test_stream_stops_after_job_is_cancelled():
    client = Mock()
    client.get.side_effect = _cancelled_stream_responses()
    job = Job("ENDPOINT_ID", "job-1", client)

    with patch("runpod.endpoint.runner.time.sleep"):
        assert list(job.stream()) == ["partial"]


async def test_async_stream_stops_after_job_is_cancelled():
    responses = _cancelled_stream_responses()
    response = AsyncMock()
    response.json.side_effect = lambda: next(responses)
    session = AsyncMock()
    session.get.return_value = response
    job = AsyncJob("ENDPOINT_ID", "job-1", session, headers={})

    with patch("runpod.endpoint.asyncio.asyncio_runner.asyncio.sleep"):
        chunks = [chunk async for chunk in job.stream()]

    assert chunks == ["partial"]


def test_stream_tolerates_response_without_stream_key():
    client = Mock()
    client.get.side_effect = [
        {"status": "IN_PROGRESS", "stream": [{"output": "partial"}]},
        {"status": "FAILED", "error": "boom"},
    ]
    job = Job("ENDPOINT_ID", "job-1", client)

    with patch("runpod.endpoint.runner.time.sleep"):
        assert list(job.stream()) == ["partial"]


class FakeClock:
    """Deterministic stand-in for the `time` module: sleeping advances it."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _slow_unfinished_client(clock, request_seconds):
    """A client whose every call takes `request_seconds` and never finishes."""
    client = Mock()

    def slow_get(*_args, **_kwargs):
        clock.now += request_seconds
        return {"id": "job-1", "status": "IN_PROGRESS"}

    client.get.side_effect = slow_get
    return client


def test_output_timeout_counts_elapsed_time_not_sleeps():
    clock = FakeClock()
    job = Job("ENDPOINT_ID", "job-1", _slow_unfinished_client(clock, 3))

    with patch("runpod.endpoint.runner.time", clock):
        with pytest.raises(TimeoutError):
            job.output(timeout=5)

    assert clock.now < 5 + 3 + 1


def test_run_sync_uses_a_single_timeout_budget(endpoint):
    clock = FakeClock()
    client = _slow_unfinished_client(clock, 0)
    endpoint.rp_client = client

    def slow_post(*_args, **_kwargs):
        clock.now += 4
        return {"id": "job-1", "status": "IN_PROGRESS"}

    client.post.side_effect = slow_post

    with patch("runpod.endpoint.runner.time", clock):
        with pytest.raises(TimeoutError):
            endpoint.run_sync({"prompt": "hi"}, timeout=5)

    assert clock.now <= 5 + 1


def test_run_sync_times_out_when_post_consumed_the_whole_budget(endpoint):
    clock = FakeClock()
    client = _slow_unfinished_client(clock, 0)
    endpoint.rp_client = client

    def slow_post(*_args, **_kwargs):
        clock.now += 5
        return {"id": "job-1", "status": "IN_PROGRESS"}

    client.post.side_effect = slow_post

    with patch("runpod.endpoint.runner.time", clock):
        with pytest.raises(TimeoutError):
            endpoint.run_sync({"prompt": "hi"}, timeout=5)

    client.get.assert_not_called()


def test_missing_api_key_message_names_the_real_module():
    from runpod.endpoint.helpers import API_KEY_NOT_SET_MSG

    assert "`runpod.api_key`" in API_KEY_NOT_SET_MSG
    assert "run_pod" not in API_KEY_NOT_SET_MSG
    assert "'your-key'`" in API_KEY_NOT_SET_MSG


def test_output_rejects_a_completion_that_arrives_after_the_deadline():
    clock = FakeClock()
    responses = iter(
        [
            (0, {"id": "job-1", "status": "IN_PROGRESS"}),
            (5, {"id": "job-1", "status": "COMPLETED", "output": "late"}),
        ]
    )
    client = Mock()

    def get(*_args, **_kwargs):
        seconds, response = next(responses)
        clock.now += seconds
        return response

    client.get.side_effect = get
    job = Job("ENDPOINT_ID", "job-1", client)

    with patch("runpod.endpoint.runner.time", clock):
        with pytest.raises(TimeoutError):
            job.output(timeout=2)


def test_output_bounds_each_status_request_by_the_remaining_budget():
    clock = FakeClock()
    client = _slow_unfinished_client(clock, 0)
    job = Job("ENDPOINT_ID", "job-1", client)

    with patch("runpod.endpoint.runner.time", clock):
        with pytest.raises(TimeoutError):
            job.output(timeout=3)

    request_timeouts = [call.kwargs["timeout"] for call in client.get.call_args_list]
    assert request_timeouts[0] <= 3
    assert all(timeout <= 3 for timeout in request_timeouts)


def test_output_does_not_retry_a_read_that_exhausted_the_deadline(endpoint):
    clock = FakeClock()
    client = endpoint.rp_client
    client.endpoint_url_base = "http://localhost"
    client.rp_session.trust_env = False
    job = Job("ENDPOINT_ID", "job-1", client)

    def slow_read(*args, **kwargs):
        clock.sleep(4)
        raise ReadTimeoutError(None, "/status/job-1", "read timed out")

    # Exercise the real requests adapter and urllib3 retry loop without a socket.
    with (
        patch("runpod.endpoint.runner.time", clock),
        patch("urllib3.util.retry.time", clock),
        patch.object(
            HTTPConnectionPool, "_make_request", side_effect=slow_read
        ) as poll,
    ):
        with pytest.raises(TimeoutError, match="Job timed out"):
            job.output(timeout=4)

        assert poll.call_count == 1
        assert clock.now == 4

        # A subsequent untimed request on the same client still retries.
        poll.reset_mock()
        with pytest.raises(requests.ConnectionError):
            job.status()
        assert poll.call_count > 1


def test_run_sync_rejects_a_completed_response_after_the_deadline(endpoint):
    clock = FakeClock()
    client = Mock()
    endpoint.rp_client = client

    def slow_post(*_args, **_kwargs):
        clock.now += 6
        return {"id": "job-1", "status": "COMPLETED", "output": "late"}

    client.post.side_effect = slow_post

    with patch("runpod.endpoint.runner.time", clock):
        with pytest.raises(TimeoutError):
            endpoint.run_sync({"prompt": "hi"}, timeout=5)


@pytest.mark.parametrize("method", ["run", "run_sync"])
def test_sync_client_does_not_rewrap_empty_input(endpoint, method):
    with patch.object(runpod.endpoint.runner.RunPodClient, "_request") as request:
        request.return_value = {"id": "job-1", "status": "COMPLETED"}
        getattr(endpoint, method)({"input": {}})

    assert request.call_args.args[2] == {"input": {}}
