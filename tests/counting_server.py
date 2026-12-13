"""Local HTTP server that counts accepted TCP connections.

Connection-reuse tests assert on ``connections`` to prove a client kept one
socket open. Each suite keeps its own request handler and adds per-test state
in a subclass; the counting and the start/stop lifecycle live here so a fix to
either applies to every suite.
"""

import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer

# the default backlog of 5 makes macOS reset concurrent connects
LISTEN_BACKLOG = 30


class CountingServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = LISTEN_BACKLOG

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.connections = 0

    def get_request(self):
        request = super().get_request()
        self.connections += 1
        return request

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}"


@contextmanager
def running_server(handler, server_class=CountingServer):
    """Serve ``handler`` on an ephemeral localhost port until the block exits."""
    server = server_class(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
