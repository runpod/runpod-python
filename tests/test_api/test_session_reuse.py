"""Repeated management API calls reuse one connection instead of reconnecting."""

import asyncio
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import aiohttp
import pytest

import runpod
from runpod.api._session import shared_requests_session
from runpod.api.graphql import run_graphql_query, run_graphql_query_async
from runpod.api.rest import run_rest_request, run_rest_request_async

CALLS = 5
THREADS = 30
SLOW_RESPONSE_SECONDS = 0.05


class _CountingServer(ThreadingHTTPServer):
    daemon_threads = True
    # the default backlog of 5 makes macOS reset concurrent connects
    request_queue_size = THREADS

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.connections = 0
        self.requests = 0
        self.authorizations = []
        self.cookies = []
        self.response_delay = 0.0

    def get_request(self):
        request = super().get_request()
        self.connections += 1
        return request


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _respond(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.requests += 1
        if self.path == "/drop":
            self.connection.close()
            self.close_connection = True
            return
        self.server.authorizations.append(self.headers.get("Authorization"))
        self.server.cookies.append(self.headers.get("Cookie"))
        time.sleep(self.server.response_delay)
        body = json.dumps({"data": {}, "id": "pod-1"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", "lb=" + self.headers.get("Authorization", "")[-1:])
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = _respond

    def log_message(self, *args):
        pass


@pytest.fixture
def api_server(monkeypatch):
    server = _CountingServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("RUNPOD_API_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(runpod, "api_key", "key")
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_sync_graphql_calls_share_one_connection(api_server):
    for _ in range(CALLS):
        run_graphql_query("query { myself { id } }")

    assert api_server.connections == 1


def test_sync_rest_calls_share_one_connection(api_server):
    for _ in range(CALLS):
        run_rest_request("GET", "/v2/pods")

    assert api_server.connections == 1


def test_async_graphql_calls_share_one_connection(api_server):
    async def run():
        for _ in range(CALLS):
            await run_graphql_query_async("query { myself { id } }")

    asyncio.run(run())

    assert api_server.connections == 1


def test_async_rest_calls_share_one_connection(api_server):
    async def run():
        for _ in range(CALLS):
            await run_rest_request_async("GET", "/v2/pods")

    asyncio.run(run())

    assert api_server.connections == 1


def test_api_key_is_read_on_every_call_not_baked_into_the_session(
    api_server, monkeypatch
):
    run_graphql_query("query { a }")
    monkeypatch.setattr(runpod, "api_key", "rotated")
    run_graphql_query("query { b }")
    run_graphql_query("query { c }", api_key="explicit")

    assert api_server.authorizations == [
        "Bearer key",
        "Bearer rotated",
        "Bearer explicit",
    ]
    assert api_server.connections == 1


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_mutations_are_not_replayed_on_a_reused_connection(api_server, method):
    """a mutation sent on a warm connection that drops must not be resent."""

    async def run():
        async with aiohttp.ClientSession() as session:
            await run_rest_request_async("GET", "/v2/pods", session=session)
            await run_rest_request_async(
                method, "/drop", session=session, max_retries=0
            )

    with pytest.raises(aiohttp.ClientError):
        asyncio.run(run())

    assert api_server.requests == 2


def test_session_is_shared_across_threads(api_server):
    sessions = []
    threads = [
        threading.Thread(target=lambda: sessions.append(shared_requests_session()))
        for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len({id(session) for session in sessions}) == 1


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_forked_child_discards_the_parents_session():
    """the fork hook, not a direct call, must give the child its own session."""
    script = textwrap.dedent(
        """
        import os
        from runpod.api._session import shared_requests_session

        parent = shared_requests_session()
        pid = os.fork()
        if pid == 0:
            os._exit(0 if shared_requests_session() is not parent else 1)

        _, status = os.waitpid(pid, 0)
        print(os.waitstatus_to_exitcode(status))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "0", result.stderr


def test_async_sessions_close_with_their_loop_without_warnings(api_server):
    """each loop gets one session and tears it down cleanly under -W error."""
    script = textwrap.dedent(
        """
        import asyncio
        from runpod.api.graphql import run_graphql_query_async

        async def main():
            for _ in range(3):
                await run_graphql_query_async("query { a }")

        for _ in range(3):
            asyncio.run(main())
        """
    )
    result = subprocess.run(
        [sys.executable, "-X", "dev", "-W", "error", "-c", script],
        env={
            "RUNPOD_API_BASE_URL": f"http://127.0.0.1:{api_server.server_port}",
            "RUNPOD_API_KEY": "key",
            "PATH": "",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Unclosed" not in result.stderr
    assert "ResourceWarning" not in result.stderr
    assert api_server.connections == 3


def test_sync_calls_do_not_send_cookies_set_for_another_api_key(api_server):
    """the session is shared by every API key, so it must not keep cookies."""
    run_graphql_query("query { a }", api_key="tenant-a")
    run_graphql_query("query { b }", api_key="tenant-b")
    run_rest_request("GET", "/v2/pods", api_key="tenant-b")

    assert api_server.cookies == [None, None, None]


def test_threaded_calls_do_not_overflow_the_connection_pool(api_server, caplog):
    """concurrent callers must not churn connections through a too-small pool."""
    api_server.response_delay = SLOW_RESPONSE_SECONDS

    with ThreadPoolExecutor(max_workers=THREADS) as pool:
        list(pool.map(lambda _: run_rest_request("GET", "/v2/pods"), range(THREADS)))

    assert "Connection pool is full" not in caplog.text
