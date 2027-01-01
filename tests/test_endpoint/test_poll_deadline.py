import json
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
import requests
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.exceptions import ReadTimeoutError

from runpod.endpoint.runner import Endpoint
from runpod.error import JobError


@contextmanager
def status_fixture(responses):
    """A real local HTTP endpoint with a deterministic script per job ID."""
    calls = Counter()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle(self):
            try:
                super().handle()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # A timed-out client may close a keep-alive connection.
                pass

        def do_GET(self):
            self.respond()

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.respond()

        def respond(self):
            calls[self.path] += 1
            script = responses[self.path]
            delay, status, headers, body = script[
                min(calls[self.path] - 1, len(script) - 1)
            ]
            time.sleep(delay)
            payload = json.dumps(body).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                for header, value in headers.items():
                    self.send_header(header, value)
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    worker.start()
    endpoint = Endpoint("fixture", api_key="not-a-real-key")
    endpoint.rp_client.endpoint_url_base = f"http://127.0.0.1:{server.server_port}"
    endpoint.rp_client.rp_session.trust_env = False
    try:
        yield endpoint, calls
    finally:
        endpoint.rp_client.rp_session.close()
        server.shutdown()
        server.server_close()
        worker.join()


COMPLETE = (0, 200, {}, {"status": "COMPLETED", "output": "done"})


def job_for(endpoint, job_id="job"):
    from runpod.endpoint.runner import Job

    return Job(endpoint.endpoint_id, job_id, endpoint.rp_client)


@pytest.mark.parametrize("status", [408, 429])
def test_status_retry_after_respects_job_deadline(status):
    path = "/fixture/status/job"
    script = [(0, status, {"Retry-After": "3"}, {}), COMPLETE]
    with status_fixture(
        {path: script, "/fixture/status/other": [(0, 429, {}, {}), COMPLETE]}
    ) as (endpoint, calls):
        start = time.monotonic()
        with pytest.raises(TimeoutError, match="Job timed out"):
            job_for(endpoint).output(timeout=0.25)
        assert time.monotonic() - start < 1.75
        assert calls[path] == 1
        # The same session still retries an untimed request normally.
        assert job_for(endpoint, "other").status() == "COMPLETED"
        assert calls["/fixture/status/other"] == 2


def test_retry_backoff_stays_within_job_deadline():
    path = "/fixture/status/job"
    script = [(0, 429, {}, {}), (0, 429, {}, {}), COMPLETE]
    with status_fixture({path: script}) as (endpoint, calls):
        start = time.monotonic()
        with pytest.raises(TimeoutError, match="Job timed out"):
            job_for(endpoint).output(timeout=0.25)
        assert time.monotonic() - start < 1.5
        assert calls[path] == 2


def test_retries_use_remaining_socket_timeout():
    path = "/fixture/status/job"
    script = [
        (1, 429, {}, {}),
        (1.1, 200, {}, {"status": "COMPLETED", "output": "late"}),
    ]
    with status_fixture({path: script}) as (endpoint, calls):
        start = time.monotonic()
        with pytest.raises(TimeoutError, match="Job timed out"):
            job_for(endpoint).output(timeout=1.35)
        assert time.monotonic() - start < 1.8
        assert calls[path] == 2


@pytest.mark.parametrize("status", [408, 429])
def test_retry_recovers_within_job_deadline(status):
    path = "/fixture/status/job"
    with status_fixture({path: [(0, status, {}, {}), COMPLETE]}) as (endpoint, calls):
        assert job_for(endpoint).output(timeout=3) == "done"
        assert calls[path] == 2


@pytest.mark.parametrize("status", [401, 404])
def test_nonretryable_http_failure_before_deadline_is_preserved(status):
    path = "/fixture/status/job"
    expected = RuntimeError if status == 401 else requests.HTTPError
    with status_fixture({path: [(0, status, {}, {})]}) as (endpoint, calls):
        with pytest.raises(expected):
            job_for(endpoint).output(timeout=3)
        assert calls[path] == 1


def test_failed_job_still_raises_job_error_after_retry():
    path = "/fixture/status/job"
    failure = (0, 200, {}, {"status": "FAILED", "error": "fixture failure"})
    with status_fixture({path: [(0, 429, {}, {}), failure]}) as (endpoint, calls):
        with pytest.raises(JobError, match="fixture failure"):
            job_for(endpoint).output(timeout=3)
        assert calls[path] == 2


def test_timed_poll_read_timeout_not_retried_after_budget():
    """The original issue, exercising the real requests/urllib3 retry loop."""
    from tests.test_endpoint.test_failed_jobs import FakeClock

    clock = FakeClock()

    def slow_read(*_args, **_kwargs):
        clock.sleep(4)
        raise ReadTimeoutError(None, "/fixture/status/job", "read timed out")

    endpoint = Endpoint("fixture", api_key="not-a-real-key")
    endpoint.rp_client.endpoint_url_base = "http://127.0.0.1:1"
    endpoint.rp_client.rp_session.trust_env = False
    try:
        with (
            patch("runpod.endpoint.runner.time", clock),
            patch("urllib3.util.retry.time", clock),
            patch.object(
                HTTPConnectionPool, "_make_request", side_effect=slow_read
            ) as poll,
        ):
            with pytest.raises(TimeoutError, match="Job timed out"):
                job_for(endpoint).output(timeout=4)
            assert poll.call_count == 1
            assert clock.now == 4
    finally:
        endpoint.rp_client.rp_session.close()


def test_run_sync_poll_retries_respect_shared_deadline():
    status_path = "/fixture/status/job"
    responses = {
        "/fixture/runsync": [(0, 200, {}, {"id": "job", "status": "IN_PROGRESS"})],
        status_path: [(0, 429, {"Retry-After": "3"}, {}), COMPLETE],
    }
    with status_fixture(responses) as (endpoint, calls):
        start = time.monotonic()
        with pytest.raises(TimeoutError, match="Job timed out"):
            endpoint.run_sync({"input": {}}, timeout=0.25)
        assert time.monotonic() - start < 1.75
        assert calls["/fixture/runsync"] == calls[status_path] == 1


def test_retry_deadline_does_not_leak_to_another_job_in_shared_client():
    path = "/fixture/status/job"
    other = "/fixture/status/other"
    responses = {
        path: [(0, 429, {"Retry-After": "3"}, {}), COMPLETE],
        other: [(0, 429, {"Retry-After": "1"}, {}), COMPLETE],
    }
    with (
        status_fixture(responses) as (endpoint, calls),
        ThreadPoolExecutor(max_workers=2) as workers,
    ):
        bounded = workers.submit(job_for(endpoint).output, 0.25)
        unbounded = workers.submit(job_for(endpoint, "other").status)
        with pytest.raises(TimeoutError, match="Job timed out"):
            bounded.result(timeout=6)
        assert unbounded.result(timeout=6) == "COMPLETED"
        assert calls[path] == 1
        assert calls[other] == 2


def test_untimed_request_from_response_hook_keeps_its_own_retry_policy():
    path = "/fixture/status/job"
    other = "/fixture/status/other"
    # The hook runs an independent status request after the outer poll has
    # started. Its delay is not the outer job's retry budget.
    responses = {path: [COMPLETE], other: [(0.4, 429, {}, {}), COMPLETE]}
    with status_fixture(responses) as (endpoint, calls):
        results = []

        def hook(response, *_args, **_kwargs):
            if response.request.url.endswith(path):
                results.append(job_for(endpoint, "other").status())

        endpoint.rp_client.rp_session.hooks["response"] = [hook]
        with pytest.raises(TimeoutError, match="Job timed out"):
            job_for(endpoint).output(timeout=0.25)
        assert results == ["COMPLETED"]
        assert calls[other] == 2


def test_same_job_untimed_request_from_response_hook_has_its_own_retry_policy():
    path = "/fixture/status/job"
    responses = {path: [COMPLETE, (0, 429, {"Retry-After": "1"}, {}), COMPLETE]}
    with status_fixture(responses) as (endpoint, calls):
        results = []
        entered = False

        def hook(response, *_args, **_kwargs):
            nonlocal entered
            if not entered and response.request.url.endswith(path):
                entered = True
                results.append(job_for(endpoint).status())

        endpoint.rp_client.rp_session.hooks["response"] = [hook]
        with pytest.raises(TimeoutError, match="Job timed out"):
            job_for(endpoint).output(timeout=0.25)
        assert results == ["COMPLETED"]
        assert calls[path] == 3


def test_same_job_timed_request_from_response_hook_has_its_own_deadline():
    path = "/fixture/status/job"
    responses = {path: [COMPLETE, (0, 429, {"Retry-After": "1"}, {}), COMPLETE]}
    with status_fixture(responses) as (endpoint, calls):
        results = []
        entered = False

        def hook(response, *_args, **_kwargs):
            nonlocal entered
            if not entered and response.request.url.endswith(path):
                entered = True
                results.append(job_for(endpoint).output(timeout=3))

        endpoint.rp_client.rp_session.hooks["response"] = [hook]
        with pytest.raises(TimeoutError, match="Job timed out"):
            job_for(endpoint).output(timeout=0.25)
        assert results == ["done"]
        assert calls[path] == 3


def test_response_hook_exception_does_not_leak_poll_context():
    path = "/fixture/status/job"
    responses = {path: [COMPLETE, (0, 429, {"Retry-After": "1"}, {}), COMPLETE]}
    with status_fixture(responses) as (endpoint, calls):
        def failing_hook(*_args, **_kwargs):
            raise requests.HTTPError("fixture hook error")

        endpoint.rp_client.rp_session.hooks["response"] = [failing_hook]
        with pytest.raises(requests.HTTPError, match="fixture hook error"):
            job_for(endpoint).output(timeout=0.25)
        endpoint.rp_client.rp_session.hooks["response"] = []
        assert job_for(endpoint).status() == "COMPLETED"
        assert calls[path] == 3


def test_raw_session_request_from_response_hook_keeps_its_own_retry_policy():
    path = "/fixture/status/job"
    other = "/fixture/status/other"
    responses = {path: [COMPLETE], other: [(0, 429, {"Retry-After": "1"}, {}), COMPLETE]}
    with status_fixture(responses) as (endpoint, calls):
        results = []

        def hook(response, *_args, **_kwargs):
            if response.request.url.endswith(path):
                result = endpoint.rp_client.rp_session.get(
                    endpoint.rp_client.endpoint_url_base + other, timeout=2
                )
                result.raise_for_status()
                results.append(result.json()["status"])

        endpoint.rp_client.rp_session.hooks["response"] = [hook]
        with pytest.raises(TimeoutError, match="Job timed out"):
            job_for(endpoint).output(timeout=0.25)
        assert results == ["COMPLETED"]
        assert calls[path] == 1
        assert calls[other] == 2


def test_timeout_does_not_turn_early_retry_exhaustion_into_job_timeout():
    path = "/fixture/status/job"
    with status_fixture({path: [(0, 429, {}, {})]}) as (endpoint, calls):
        # No backoff: exhaustion happens well before the job deadline.
        adapter = endpoint.rp_client.rp_session.get_adapter("http://127.0.0.1")
        adapter.max_retries = adapter.max_retries.new(total=1, backoff_factor=0)
        with pytest.raises(requests.exceptions.RetryError):
            job_for(endpoint).output(timeout=3)
        assert calls[path] == 2


def test_cached_terminal_status_missing_output_still_obeys_timeout():
    path = "/fixture/status/job"
    script = [
        (0, 200, {}, {"status": "COMPLETED"}),
        (0, 429, {"Retry-After": "3"}, {}),
        COMPLETE,
    ]
    with status_fixture({path: script}) as (endpoint, calls):
        job = job_for(endpoint)
        assert job.status() == "COMPLETED"
        start = time.monotonic()
        with pytest.raises(TimeoutError, match="Job timed out"):
            job.output(timeout=0.25)
        assert time.monotonic() - start < 1.75
        assert calls[path] == 2


@pytest.mark.parametrize("timeout", [-1, 0, 3])
def test_cached_terminal_status_can_still_retrieve_aggregate_output(timeout):
    path = "/fixture/status/job"
    script = [(0, 200, {}, {"status": "COMPLETED"}), (0, 429, {}, {}), COMPLETE]
    with status_fixture({path: script}) as (endpoint, calls):
        job = job_for(endpoint)
        assert job.status() == "COMPLETED"
        assert job.output(timeout=timeout) == "done"
        assert calls[path] == 3


@pytest.mark.parametrize("timeout", [-1, 0, 3])
def test_cached_complete_output_does_not_repeat_network_request(timeout):
    path = "/fixture/status/job"
    with status_fixture({path: [COMPLETE]}) as (endpoint, calls):
        job = job_for(endpoint)
        assert job.status() == "COMPLETED"
        assert job.output(timeout=timeout) == "done"
        assert calls[path] == 1


def test_retry_after_within_deadline_is_respected():
    path = "/fixture/status/job"
    with status_fixture({path: [(0, 429, {"Retry-After": "1"}, {}), COMPLETE]}) as (
        endpoint,
        calls,
    ):
        start = time.monotonic()
        assert job_for(endpoint).output(timeout=3) == "done"
        assert time.monotonic() - start >= 0.9
        assert calls[path] == 2
