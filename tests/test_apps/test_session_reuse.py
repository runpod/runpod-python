"""runpod.apps reuses one session per event loop and closes it with the loop."""

import json
import os
import subprocess
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from runpod.api.graphql import run_graphql_query_async
from runpod.apps import targets as apps_targets
from runpod.apps import tasks as apps_tasks
from runpod.apps.context import block
from runpod.apps.targets import _request_json
from runpod.apps.utils.network import get_json

CALLS = 5


class _CountingServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.connections = 0
        self.failures_left = 0

    def get_request(self):
        request = super().get_request()
        self.connections += 1
        return request


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _respond(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        status, reply = 200, {"status": "DONE", "response": {"ok": True}}
        if self.server.failures_left > 0:
            self.server.failures_left -= 1
            status, reply = 503, {"error": "busy"}
        body = json.dumps(reply).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _respond

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    srv = _CountingServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    srv.url = f"http://127.0.0.1:{srv.server_port}"
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join()


async def test_sequential_requests_share_one_connection(server):
    for _ in range(CALLS):
        await _request_json("GET", f"{server.url}/status", {}, timeout=10)

    assert server.connections == 1


async def test_retries_reuse_the_connection(server, monkeypatch):
    monkeypatch.setattr(apps_targets, "RETRY_BASE_DELAY", 0)
    server.failures_left = apps_targets.RETRY_ATTEMPTS - 1

    result = await _request_json("GET", f"{server.url}/status", {}, timeout=10)

    assert result["status"] == "DONE"
    assert server.connections == 1


async def test_get_json_shares_the_connection(server):
    for _ in range(CALLS):
        await get_json(f"{server.url}/status", {}, timeout=10)

    assert server.connections == 1


async def test_task_polls_share_one_connection(server, monkeypatch):
    monkeypatch.setattr(apps_tasks, "_proxy_url", lambda pod_id: server.url)
    transport = apps_tasks._TaskTransport(api=None)
    transport.pod_id = "pod-1"

    await transport.wait_ready(timeout=5)
    for _ in range(CALLS):
        assert await transport.poll_result() == {"ok": True}

    assert server.connections == 1


async def test_apps_and_management_api_share_one_connection(server, monkeypatch):
    """apps calls use the same per-loop session as runpod.api calls."""
    monkeypatch.setenv("RUNPOD_API_BASE_URL", server.url)

    await _request_json("GET", f"{server.url}/status", {}, timeout=10)
    await run_graphql_query_async("{ myself { id } }", anonymous=True)

    assert server.connections == 1


def test_background_loop_calls_share_one_connection(server):
    """the sync .remote() bridge runs every call on one long-lived loop."""

    async def call():
        return await _request_json("GET", f"{server.url}/status", {}, timeout=10)

    for _ in range(CALLS):
        block(call())

    assert server.connections == 1


def _run_script(server, script):
    return subprocess.run(
        [sys.executable, "-X", "dev", "-W", "error", "-c", textwrap.dedent(script)],
        env={"URL": server.url, "PATH": ""},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_each_loop_gets_its_own_session_and_closes_it_cleanly(server):
    """asyncio.run loops come and go; none may leak an unclosed session."""
    result = _run_script(
        server,
        """
        import asyncio, os
        from runpod.apps.targets import _request_json

        async def main():
            for _ in range(3):
                await _request_json("GET", os.environ["URL"], {}, timeout=10)

        for _ in range(4):
            asyncio.run(main())
        """,
    )

    assert result.returncode == 0, result.stderr
    assert "Unclosed" not in result.stderr
    assert "ResourceWarning" not in result.stderr
    assert server.connections == 4


def test_background_loop_session_is_closed_at_exit(server):
    result = _run_script(
        server,
        """
        import asyncio, os
        from runpod.apps.context import block
        from runpod.apps.targets import _request_json

        async def call():
            return await _request_json("GET", os.environ["URL"], {}, timeout=10)

        for _ in range(3):
            block(call())
        """,
    )

    assert result.returncode == 0, result.stderr
    assert "Unclosed" not in result.stderr
    assert server.connections == 1


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_forked_child_forgets_the_parents_sessions(server):
    """a child must not close or reuse pooled sockets it shares with the parent."""
    result = _run_script(
        server,
        """
        import asyncio, os
        from runpod import _loop_session as loop_session

        async def main():
            await loop_session.get_session()
            assert loop_session._sessions, "parent should hold a session"
            pid = os.fork()
            if pid == 0:
                os._exit(0 if not loop_session._sessions else 1)
            _, status = os.waitpid(pid, 0)
            assert os.waitstatus_to_exitcode(status) == 0

        asyncio.run(main())
        """,
    )

    assert result.returncode == 0, result.stderr
