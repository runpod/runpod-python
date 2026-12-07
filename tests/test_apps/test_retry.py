"""tests for transient-failure retry in the http layer."""

import asyncio
import contextlib
import json
import socket
import threading
import time
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import aiohttp
import pytest

from runpod.api.http import HTTPClient
from runpod.apps.errors import AppHTTPError, EndpointNotFound, JobNotFound
from runpod.apps.targets import (
    JOB_PROPAGATION_ATTEMPTS,
    RETRY_ATTEMPTS,
    QueueClient,
    _post_json,
    _request_json,
)


@pytest.fixture
def flaky_server():
    """local server whose first responses are scripted status codes."""
    state = {"script": [], "hits": 0, "release": threading.Event()}

    class Handler(BaseHTTPRequestHandler):
        def _respond(self):
            state["hits"] += 1
            if state.get("stall"):
                state["release"].wait(5)
                self.close_connection = True
                return
            if state.get("disconnect"):
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            if state["hits"] <= len(state["script"]):
                status = state["script"][state["hits"] - 1]
                self.send_response(status)
                self.end_headers()
                self.wfile.write(state.get("body", b"scripted"))
                return
            body = json.dumps({"ok": True, "hits": state["hits"]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _respond

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.state = state
    server.url = f"http://127.0.0.1:{server.server_address[1]}/run"
    yield server
    state["release"].set()
    server.shutdown()
    server.server_close()
    thread.join()


async def test_retries_transient_5xx_then_succeeds(flaky_server):
    flaky_server.state["script"] = [520, 502]
    with patch("runpod.apps.targets.RETRY_BASE_DELAY", 0.01):
        data = await _request_json("GET", flaky_server.url, {}, timeout=10)
    assert data["ok"] is True
    assert data["hits"] == 3


async def test_read_retries_share_one_session_and_close_it(flaky_server):
    flaky_server.state["script"] = [520, 502]
    sessions = []
    original_stream = HTTPClient.stream

    @asynccontextmanager
    async def stream(client, *args, **kwargs):
        sessions.append(client.session)
        async with original_stream(client, *args, **kwargs) as response:
            yield response

    with (
        patch("runpod.apps.targets.RETRY_BASE_DELAY", 0.01),
        patch.object(HTTPClient, "stream", stream),
    ):
        assert (await _request_json("GET", flaky_server.url, {}, timeout=10))["ok"]
    assert len(sessions) == 3
    assert all(session is sessions[0] for session in sessions)
    assert sessions[0].closed


async def test_exhausted_retries_raise_last_error(flaky_server):
    flaky_server.state["script"] = [503] * (RETRY_ATTEMPTS + 2)
    with patch("runpod.apps.targets.RETRY_BASE_DELAY", 0.01):
        with pytest.raises(AppHTTPError) as exc_info:
            await _request_json("GET", flaky_server.url, {}, timeout=10)
    assert exc_info.value.status == 503
    assert exc_info.value.body_excerpt == "scripted"
    assert flaky_server.state["hits"] == RETRY_ATTEMPTS


async def test_404_not_retried_maps_to_endpoint_not_found(flaky_server):
    flaky_server.state["script"] = [404]
    with pytest.raises(EndpointNotFound):
        await _post_json(
            flaky_server.url,
            {"x": 1},
            {},
            timeout=10,
            app_name="a",
            resource_name="r",
        )
    assert flaky_server.state["hits"] == 1


async def test_job_404_retried_during_propagation(flaky_server):
    flaky_server.state["script"] = [404, 404]
    with patch("runpod.apps.targets.RETRY_BASE_DELAY", 0.01):
        data = await _request_json(
            "GET",
            flaky_server.url,
            {},
            timeout=10,
            retry_not_found=True,
        )
    assert data["ok"] is True
    assert flaky_server.state["hits"] == 3


async def test_persistent_job_404_exhausts_retries(flaky_server):
    flaky_server.state["script"] = [404] * JOB_PROPAGATION_ATTEMPTS
    with patch("runpod.apps.targets.RETRY_BASE_DELAY", 0.01):
        with pytest.raises(EndpointNotFound):
            await _request_json(
                "GET",
                flaky_server.url,
                {},
                timeout=10,
                retry_not_found=True,
            )
    assert flaky_server.state["hits"] == JOB_PROPAGATION_ATTEMPTS


async def test_client_4xx_not_retried(flaky_server):
    flaky_server.state["script"] = [400]
    with pytest.raises(AppHTTPError) as exc_info:
        await _post_json(flaky_server.url, {"x": 1}, {}, timeout=10)
    assert exc_info.value.status == 400
    assert exc_info.value.body_excerpt == "scripted"
    assert flaky_server.state["hits"] == 1


async def test_connection_error_retried():
    # every attempt fails to connect: all attempts consumed, last error raised
    calls = []

    @contextlib.asynccontextmanager
    async def refuse_connection(self, method, url, **kwargs):
        calls.append((method, url))
        raise aiohttp.ClientConnectionError("connection reset")
        yield

    with (
        patch.object(aiohttp.ClientSession, "request", refuse_connection),
        patch("runpod.apps.targets.RETRY_BASE_DELAY", 0.01),
    ):
        with pytest.raises(aiohttp.ClientConnectionError):
            await _request_json("GET", "http://retry-test.invalid/run", {}, timeout=5)

    assert len(calls) == RETRY_ATTEMPTS


@pytest.mark.parametrize("operation", ["run", "invoke", "retry"])
@pytest.mark.parametrize("failure", [503, "disconnect"])
async def test_submission_is_not_repeated_after_ambiguous_failure(
    flaky_server, monkeypatch, operation, failure
):
    import runpod

    monkeypatch.setattr(runpod, "endpoint_url_base", flaky_server.url)
    if failure == "disconnect":
        flaky_server.state["disconnect"] = True
    else:
        flaky_server.state["script"] = [failure]
    client = QueueClient("endpoint", lambda: {})
    error_type = (
        aiohttp.ClientConnectionError if failure == "disconnect" else AppHTTPError
    )
    with pytest.raises(error_type):
        if operation == "invoke":
            await client.invoke({"input": {}}, timeout=10)
        elif operation == "retry":
            await client.retry("job")
        else:
            await client.run({"input": {}})
    assert flaky_server.state["hits"] == 1


async def test_sync_transport_timeout_does_not_resubmit(flaky_server, monkeypatch):
    import runpod

    monkeypatch.setattr(runpod, "endpoint_url_base", flaky_server.url)
    flaky_server.state["stall"] = True
    client = QueueClient("endpoint", lambda: {})

    with pytest.raises(asyncio.TimeoutError):
        await client.invoke({"input": {}}, timeout=0.2)

    assert flaky_server.state["hits"] == 1


JOB_SCOPED_CALLS = {
    "cancel": lambda client: client.cancel("missing-job"),
    "retry": lambda client: client.retry("missing-job"),
    "stream": lambda client: client.stream("missing-job", timeout=10).__anext__(),
}


@pytest.mark.parametrize("operation", sorted(JOB_SCOPED_CALLS))
async def test_unknown_job_404_fails_fast(flaky_server, monkeypatch, operation):
    import runpod

    monkeypatch.setattr(runpod, "endpoint_url_base", flaky_server.url)
    flaky_server.state["script"] = [404] * JOB_PROPAGATION_ATTEMPTS
    client = QueueClient("endpoint", lambda: {}, app_name="a", resource_name="r")

    started = time.monotonic()
    with pytest.raises(JobNotFound) as exc_info:
        await JOB_SCOPED_CALLS[operation](client)

    assert time.monotonic() - started < 1.0
    assert flaky_server.state["hits"] == 1
    assert exc_info.value.job_id == "missing-job"
    assert exc_info.value.status == 404
    assert not isinstance(exc_info.value, EndpointNotFound)


ENDPOINT_NOT_FOUND_BODY = json.dumps(
    {"status": 404, "title": "Not Found", "detail": "endpoint not found"}
).encode()


@pytest.mark.parametrize("operation", sorted(JOB_SCOPED_CALLS))
async def test_missing_endpoint_404_on_job_route_maps_to_endpoint_not_found(
    flaky_server, monkeypatch, operation
):
    import runpod

    monkeypatch.setattr(runpod, "endpoint_url_base", flaky_server.url)
    flaky_server.state["script"] = [404] * JOB_PROPAGATION_ATTEMPTS
    flaky_server.state["body"] = ENDPOINT_NOT_FOUND_BODY
    client = QueueClient("endpoint", lambda: {}, app_name="a", resource_name="r")

    with pytest.raises(EndpointNotFound) as exc_info:
        await JOB_SCOPED_CALLS[operation](client)

    assert flaky_server.state["hits"] == 1
    assert exc_info.value.app_name == "a"
    assert exc_info.value.resource_name == "r"


async def test_endpoint_404_on_run_still_maps_to_endpoint_not_found(
    flaky_server, monkeypatch
):
    import runpod

    monkeypatch.setattr(runpod, "endpoint_url_base", flaky_server.url)
    flaky_server.state["script"] = [404]
    client = QueueClient("endpoint", lambda: {}, app_name="a", resource_name="r")

    with pytest.raises(EndpointNotFound):
        await client.run({"input": {}})


async def test_unknown_job_404_uses_sanitized_diagnostics(flaky_server, monkeypatch):
    import runpod

    secret = "synthetic-header-secret"
    monkeypatch.setattr(runpod, "endpoint_url_base", flaky_server.url)
    flaky_server.state["script"] = [404]
    client = QueueClient(
        "endpoint",
        lambda: {"Authorization": f"Bearer {secret}"},
        app_name="a",
        resource_name="r",
    )

    with pytest.raises(JobNotFound) as exc_info:
        await client.cancel(secret)

    assert secret not in exc_info.value.url
    assert exc_info.value.url.endswith("/cancel/%5Bredacted%5D")
    assert exc_info.value.body_excerpt == "scripted"
