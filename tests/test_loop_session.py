"""tests for the shared per-loop aiohttp session module."""

import asyncio
import gc
import os
import subprocess
import sys
import textwrap
import threading
import time
import warnings
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from runpod import loop_session

RUNS = 20


def test_import_does_not_load_aiohttp():
    """importing the module stays cheap so lazy importers keep their gains."""
    script = "import sys\nimport runpod.loop_session\nprint('aiohttp' in sys.modules)\n"
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"


@pytest.fixture(autouse=True)
def _no_sessions_left():
    yield
    with loop_session._lock:
        loop_session._sessions.clear()


def test_asyncio_run_frees_loop_and_session():
    """a sync caller using asyncio.run per job must not retain every loop."""
    loops = []

    async def use_session():
        await loop_session.get_session()
        loops.append(weakref.ref(asyncio.get_running_loop()))

    for _ in range(RUNS):
        asyncio.run(use_session())
    gc.collect()

    assert len(loop_session._sessions) == 0
    assert all(ref() is None for ref in loops)


def test_loop_closed_without_shutdown_is_dropped_on_next_use():
    """loop.close() skips async generator finalization; the entry must not leak."""
    loop = asyncio.new_event_loop()
    loop.run_until_complete(loop_session.get_session())
    loop.close()
    loop_ref = weakref.ref(loop)
    del loop

    async def use_session():
        await loop_session.get_session()

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ResourceWarning)
        asyncio.run(use_session())
        gc.collect()

    assert loop_ref() is None
    assert len(loop_session._sessions) == 0


def test_closed_loop_is_dropped_on_cache_hit():
    """a loop closed by hand is released even when the next call reuses a session."""
    live = asyncio.new_event_loop()
    closed = asyncio.new_event_loop()
    try:
        live.run_until_complete(loop_session.get_session())
        closed.run_until_complete(loop_session.get_session())
        closed.close()

        live.run_until_complete(loop_session.get_session())

        assert closed not in loop_session._sessions
        assert live in loop_session._sessions
    finally:
        live.run_until_complete(live.shutdown_asyncgens())
        live.close()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_forked_child_does_not_close_parent_session():
    """finalizing an inherited loop in a child must leave the parent's session open."""
    script = textwrap.dedent(
        """
        import asyncio, os, selectors
        from runpod import loop_session

        # select() has no kernel object to lose across fork, unlike kqueue
        loop = asyncio.SelectorEventLoop(selectors.SelectSelector())
        session = loop.run_until_complete(loop_session.get_session())

        pid = os.fork()
        if pid == 0:
            loop.run_until_complete(loop.shutdown_asyncgens())
            os._exit(0 if not session.closed else 1)

        _, status = os.waitpid(pid, 0)
        print(os.waitstatus_to_exitcode(status))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "0", result.stderr


def test_shared_session_has_no_connection_cap():
    """one shared pool must not queue fan-out behind aiohttp's default 100 sockets."""

    async def connector_limit():
        session = await loop_session.get_session()
        return session.connector.limit

    assert asyncio.run(connector_limit()) == 0


class _CookieHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802 - http.server naming
        self.server.cookies_seen.append(self.headers.get("Cookie"))
        self.send_response(200)
        self.send_header("Set-Cookie", "lb=tenant-a; Path=/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def cookie_server():
    server = ThreadingHTTPServer(("localhost", 0), _CookieHandler)
    server.daemon_threads = True
    server.cookies_seen = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def test_cookies_do_not_carry_between_callers(cookie_server):
    """callers with different API keys share the session, so it must not keep cookies."""
    url = f"http://localhost:{cookie_server.server_address[1]}/"

    async def two_calls():
        session = await loop_session.get_session()
        for _ in range(2):
            async with session.get(url) as response:
                await response.read()

    asyncio.run(two_calls())

    assert cookie_server.cookies_seen == [None, None]


def test_loops_closed_by_hand_do_not_log_unclosed_sessions():
    """a loop closed without finalization must not make aiohttp log a leak."""
    script = textwrap.dedent(
        """
        import asyncio, gc, threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from runpod import loop_session

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}/"

        async def call():
            session = await loop_session.get_session()
            async with session.get(url) as response:
                await response.read()

        for _ in range(3):
            loop = asyncio.new_event_loop()
            loop.run_until_complete(call())
            loop.close()
        asyncio.run(call())
        gc.collect()
        print(len(loop_session._sessions))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "0"
    assert "Unclosed" not in result.stderr


def test_last_loop_closed_by_hand_does_not_log_unclosed_session_at_exit():
    """with no later call to drop it, the exit hook must mark the session closed."""
    script = textwrap.dedent(
        """
        import asyncio, threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from runpod import loop_session

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}/"

        async def call():
            session = await loop_session.get_session()
            async with session.get(url) as response:
                await response.read()

        loop = asyncio.new_event_loop()
        loop.run_until_complete(call())
        loop.close()
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "Unclosed" not in result.stderr


def _start_loop_thread():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    asyncio.run_coroutine_threadsafe(loop_session.get_session(), loop).result(timeout=5)
    return loop, thread


def test_exit_hook_closes_blocked_loops_concurrently(monkeypatch):
    """each blocked loop must not add its own full timeout to interpreter exit."""
    timeout = 0.5
    blocked_loops = 3
    monkeypatch.setattr(loop_session, "ATEXIT_CLOSE_TIMEOUT_SECONDS", timeout)
    release = threading.Event()
    started = [_start_loop_thread() for _ in range(blocked_loops)]
    for loop, _ in started:
        loop.call_soon_threadsafe(release.wait)

    try:
        begin = time.monotonic()
        loop_session._close_remaining_sessions()  # pylint: disable=protected-access
        elapsed = time.monotonic() - begin
    finally:
        release.set()
        for loop, thread in started:
            session = asyncio.run_coroutine_threadsafe(
                loop_session.get_session(), loop
            ).result(timeout=5)
            asyncio.run_coroutine_threadsafe(session.close(), loop).result(timeout=5)
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=5)
            loop.close()

    assert elapsed < timeout * 2


def test_exit_hook_survives_loop_closing_before_close_is_scheduled():
    """a loop that closes between the running check and scheduling must not
    abort cleanup of the other loops or leave a close coroutine un-awaited."""
    closing_loop, closing_thread = _start_loop_thread()
    closing_session = asyncio.run_coroutine_threadsafe(
        loop_session.get_session(), closing_loop
    ).result(timeout=5)
    closing_loop.call_soon_threadsafe(closing_loop.stop)
    closing_thread.join(timeout=5)

    def is_running_then_close():
        # the race: reported running, closed before the close is scheduled.
        # close() checks is_running itself, so restore it first.
        del closing_loop.is_running
        closing_loop.close()
        return True

    closing_loop.is_running = is_running_then_close
    other_loop, other_thread = _start_loop_thread()
    other_session = asyncio.run_coroutine_threadsafe(
        loop_session.get_session(), other_loop
    ).result(timeout=5)

    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            loop_session._close_remaining_sessions()  # pylint: disable=protected-access
            gc.collect()
    finally:
        other_loop.call_soon_threadsafe(other_loop.stop)
        other_thread.join(timeout=5)
        other_loop.close()

    assert closing_session.connector is None or closing_session.connector.closed
    assert other_session.closed
    assert not [w for w in caught if "was never awaited" in str(w.message)]
