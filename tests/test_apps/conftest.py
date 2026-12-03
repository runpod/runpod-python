"""shared fixtures for apps tests."""

import socket
import struct
import threading
from unittest.mock import AsyncMock

import pytest

from runpod.apps import gpu as _gpu

ACCEPT_POLL_SECONDS = 0.05
# struct linger {l_onoff=1, l_linger=0}: close() sends RST instead of FIN
RESET_ON_CLOSE = struct.pack("ii", 1, 0)


@pytest.fixture(autouse=True)
def offline_gpu_catalog(monkeypatch):
    """payload builders read the live gpu catalog; keep tests offline and
    deterministic on the static pool table unless a test overrides it."""
    monkeypatch.setattr(_gpu, "live_pool_members", lambda: None)
    monkeypatch.setattr(_gpu, "live_pool_members_async", AsyncMock(return_value=None))


@pytest.fixture
def resetting_tcp_port():
    """A localhost port that resets every connection for the whole test.

    pytest-asyncio's unused_tcp_port releases the port before the test runs,
    so another process (a parallel test run, say) can bind it and receive the
    requests meant to fail. This fixture keeps the port held by a listener
    that accepts each connection and closes it with SO_LINGER 0, which sends
    a TCP reset. A bound socket that never listens would be simpler, but
    macOS drops connects to it until they time out instead of refusing them.
    """
    stop = threading.Event()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(ACCEPT_POLL_SECONDS)

        def reset_connections():
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, RESET_ON_CLOSE)
                conn.close()

        thread = threading.Thread(target=reset_connections, daemon=True)
        thread.start()
        yield listener.getsockname()[1]
        stop.set()
        thread.join()
