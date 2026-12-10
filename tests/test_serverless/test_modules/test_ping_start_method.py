"""
Regression test: the heartbeat process must not re-import the user's handler.

Python 3.14 changed the default multiprocessing start method on Linux from
"fork" to "forkserver". Under forkserver (and spawn) the child re-imports the
parent's __main__ module as __mp_main__. Serverless handler scripts call
runpod.serverless.start() at module level, so the ping child re-ran the user's
module, tried to start another process during bootstrapping, crashed, and never
sent a ping. The worker then looked dead to the platform.

The test forces "forkserver" as the default start method so it reproduces the
3.14 behavior on every supported Python version.
"""

import http.server
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time

import psutil
import pytest

from tests.process_guard import is_alive

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Serverless workers run on Linux; fork is only used there.",
)

PING_WAIT_SECONDS = 15
SHUTDOWN_WAIT_SECONDS = 5
HANDLER_SCRIPT = textwrap.dedent(
    """
    import multiprocessing
    import os
    import time

    multiprocessing.set_start_method("forkserver", force=True)

    with open(os.environ["IMPORT_LOG"], "a", encoding="utf-8") as log:
        log.write(__name__ + "\\n")

    from runpod.serverless.modules.rp_ping import Heartbeat
    from runpod.serverless.modules.worker_state import PingJobMirror

    Heartbeat().start_ping(PingJobMirror())
    time.sleep(float(os.environ["HOLD_SECONDS"]))
    """
)


# A worker that keeps running after starting its heartbeat, with a ping
# interval far longer than the test, so the ping child is always mid-wait.
KILLED_WORKER_SCRIPT = textwrap.dedent(
    """
    import multiprocessing
    import os
    import time

    from runpod.serverless.modules.rp_ping import Heartbeat
    from runpod.serverless.modules.worker_state import PingJobMirror

    if __name__ == "__main__":
        # keep a reference: a spawned child unpickles the mirror after start
        mirror = PingJobMirror()
        Heartbeat().start_ping(mirror)
        (child,) = multiprocessing.active_children()
        with open(os.environ["CHILD_PID_FILE"], "w", encoding="utf-8") as out:
            out.write(str(child.pid))
        time.sleep(float(os.environ["HOLD_SECONDS"]))
    """
)
# Same worker, but it forks a long-lived child after starting the heartbeat.
# The forked child inherits the worker's end of the heartbeat's sentinel pipe,
# so the sentinel stays unreadable after the worker dies.
FORKING_WORKER_SCRIPT = textwrap.dedent(
    """
    import multiprocessing
    import os
    import time

    from runpod.serverless.modules.rp_ping import Heartbeat
    from runpod.serverless.modules.worker_state import PingJobMirror

    if __name__ == "__main__":
        mirror = PingJobMirror()
        Heartbeat().start_ping(mirror)
        (child,) = multiprocessing.active_children()
        forked = os.fork()
        if forked == 0:
            time.sleep(float(os.environ["HOLD_SECONDS"]))
            os._exit(0)
        with open(os.environ["CHILD_PID_FILE"], "w", encoding="utf-8") as out:
            out.write(f"{child.pid} {forked}")
        time.sleep(float(os.environ["HOLD_SECONDS"]))
    """
)
LONG_PING_INTERVAL_MS = "600000"
CHILD_EXIT_WAIT_SECONDS = 5


class _PingRecorder(http.server.BaseHTTPRequestHandler):
    pings = []
    # While set, requests are recorded but get no response until released.
    stall = False
    release = threading.Event()

    def do_GET(self):  # noqa: N802 - http.server API
        _PingRecorder.pings.append(self.path)
        if _PingRecorder.stall:
            _PingRecorder.release.wait()
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_args):
        return


@pytest.fixture(name="ping_server")
def fixture_ping_server():
    _PingRecorder.pings = []
    _PingRecorder.stall = False
    _PingRecorder.release = threading.Event()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PingRecorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    _PingRecorder.release.set()
    server.shutdown()
    server.server_close()


def _wait_for_ping(timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _PingRecorder.pings:
            return True
        time.sleep(0.1)
    return False


@linux_only
def test_heartbeat_pings_without_reimporting_handler(tmp_path, ping_server):
    handler = tmp_path / "handler.py"
    handler.write_text(HANDLER_SCRIPT, encoding="utf-8")
    import_log = tmp_path / "imports.log"
    port = ping_server.server_address[1]

    env = {
        **os.environ,
        "IMPORT_LOG": str(import_log),
        "HOLD_SECONDS": str(PING_WAIT_SECONDS),
        "RUNPOD_AI_API_KEY": "test-key",
        "RUNPOD_POD_ID": "test-pod",
        "RUNPOD_WEBHOOK_PING": f"http://127.0.0.1:{port}/ping/$RUNPOD_POD_ID",
    }
    proc = subprocess.Popen(
        [sys.executable, str(handler)],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        pinged = _wait_for_ping(PING_WAIT_SECONDS)
    finally:
        # The forked ping child shares the pipe; kill the whole group.
        os.killpg(proc.pid, signal.SIGKILL)
        output = proc.communicate(timeout=SHUTDOWN_WAIT_SECONDS)[0]
        output = output.decode(errors="replace")

    imports = import_log.read_text(encoding="utf-8").split()
    assert imports == ["__main__"], f"handler re-imported in child:\n{output}"
    assert pinged, f"heartbeat never pinged:\n{output}"
    assert _PingRecorder.pings[0].startswith("/ping/test-pod")


def test_ping_process_context_forks_on_linux(monkeypatch):
    from runpod.serverless.modules import worker_state

    # Record the requested start method instead of building a real context:
    # "fork" does not exist on Windows, where this test also runs.
    requested = []
    sentinel = object()

    def fake_get_context(method=None):
        requested.append(method)
        return sentinel

    monkeypatch.setattr(worker_state.sys, "platform", "linux")
    monkeypatch.setattr(worker_state.multiprocessing, "get_context", fake_get_context)

    assert worker_state.ping_process_context() is sentinel
    assert requested == ["fork"]


def test_ping_process_context_keeps_default_elsewhere(monkeypatch):
    import multiprocessing

    from runpod.serverless.modules import worker_state

    monkeypatch.setattr(worker_state.sys, "platform", "darwin")
    expected = multiprocessing.get_context().get_start_method()
    assert worker_state.ping_process_context().get_start_method() == expected


def _wait_for_exit(pid, timeout):
    """True once `pid` has exited. An unreaped zombie counts as exited: in a
    container whose PID 1 does not reap orphans, it never disappears."""
    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return True
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_alive(proc):
            return True
        time.sleep(0.1)
    return False


def _read_pids(path, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            text = path.read_text(encoding="utf-8").split()
            if text:
                return [int(pid) for pid in text]
        time.sleep(0.1)
    raise AssertionError(f"worker never wrote {path.name}")


def test_heartbeat_exits_when_worker_is_killed(tmp_path, ping_server):
    """A hard-killed worker skips atexit, so nothing terminates its daemon
    ping child. The child must notice on its own, or it keeps reporting a
    dead worker as alive."""
    worker = tmp_path / "worker.py"
    worker.write_text(KILLED_WORKER_SCRIPT, encoding="utf-8")
    child_pid_file = tmp_path / "child.pid"
    port = ping_server.server_address[1]

    env = {
        **os.environ,
        "CHILD_PID_FILE": str(child_pid_file),
        "HOLD_SECONDS": str(PING_WAIT_SECONDS * 4),
        "RUNPOD_AI_API_KEY": "test-key",
        "RUNPOD_POD_ID": "test-pod",
        "RUNPOD_PING_INTERVAL": LONG_PING_INTERVAL_MS,
        "RUNPOD_WEBHOOK_PING": f"http://127.0.0.1:{port}/ping/$RUNPOD_POD_ID",
    }
    proc = subprocess.Popen(
        [sys.executable, str(worker)],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_pid = None
    try:
        assert _wait_for_ping(PING_WAIT_SECONDS), "heartbeat never pinged"
        (child_pid,) = _read_pids(child_pid_file, PING_WAIT_SECONDS)
        proc.kill()
        proc.wait(timeout=SHUTDOWN_WAIT_SECONDS)

        assert _wait_for_exit(child_pid, CHILD_EXIT_WAIT_SECONDS), (
            "ping process outlived the killed worker"
        )
    finally:
        proc.kill()
        if child_pid is not None and psutil.pid_exists(child_pid):
            psutil.Process(child_pid).kill()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_heartbeat_exits_when_worker_dies_with_a_forked_child(tmp_path, ping_server):
    """A child the worker forks inherits the worker's end of the heartbeat's
    sentinel pipe, so the sentinel never fires when only the worker dies. The
    heartbeat must still notice it has been orphaned."""
    worker = tmp_path / "worker.py"
    worker.write_text(FORKING_WORKER_SCRIPT, encoding="utf-8")
    child_pid_file = tmp_path / "child.pid"
    port = ping_server.server_address[1]

    env = {
        **os.environ,
        "CHILD_PID_FILE": str(child_pid_file),
        "HOLD_SECONDS": str(PING_WAIT_SECONDS * 4),
        "RUNPOD_AI_API_KEY": "test-key",
        "RUNPOD_POD_ID": "test-pod",
        "RUNPOD_PING_INTERVAL": LONG_PING_INTERVAL_MS,
        "RUNPOD_WEBHOOK_PING": f"http://127.0.0.1:{port}/ping/$RUNPOD_POD_ID",
    }
    proc = subprocess.Popen(
        [sys.executable, str(worker)],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pids = []
    try:
        assert _wait_for_ping(PING_WAIT_SECONDS), "heartbeat never pinged"
        pids = _read_pids(child_pid_file, PING_WAIT_SECONDS)
        heartbeat_pid = pids[0]
        proc.kill()
        proc.wait(timeout=SHUTDOWN_WAIT_SECONDS)

        assert _wait_for_exit(heartbeat_pid, CHILD_EXIT_WAIT_SECONDS), (
            "ping process outlived the killed worker"
        )
    finally:
        proc.kill()
        for pid in pids:
            if psutil.pid_exists(pid):
                psutil.Process(pid).kill()


def test_heartbeat_exits_when_worker_is_killed_mid_ping(tmp_path, ping_server):
    """A ping endpoint that accepts the request but never answers holds the
    heartbeat in the request for its timeout and every retry. The heartbeat
    must still exit as soon as its worker dies."""
    _PingRecorder.stall = True
    worker = tmp_path / "worker.py"
    worker.write_text(KILLED_WORKER_SCRIPT, encoding="utf-8")
    child_pid_file = tmp_path / "child.pid"
    port = ping_server.server_address[1]

    env = {
        **os.environ,
        "CHILD_PID_FILE": str(child_pid_file),
        "HOLD_SECONDS": str(PING_WAIT_SECONDS * 4),
        "RUNPOD_AI_API_KEY": "test-key",
        "RUNPOD_POD_ID": "test-pod",
        "RUNPOD_PING_INTERVAL": LONG_PING_INTERVAL_MS,
        "RUNPOD_WEBHOOK_PING": f"http://127.0.0.1:{port}/ping/$RUNPOD_POD_ID",
    }
    proc = subprocess.Popen(
        [sys.executable, str(worker)],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_pid = None
    try:
        assert _wait_for_ping(PING_WAIT_SECONDS), "heartbeat never sent a ping"
        (child_pid,) = _read_pids(child_pid_file, PING_WAIT_SECONDS)
        proc.kill()
        proc.wait(timeout=SHUTDOWN_WAIT_SECONDS)

        assert _wait_for_exit(child_pid, CHILD_EXIT_WAIT_SECONDS), (
            "ping process stayed in a stalled request after the worker died"
        )
    finally:
        proc.kill()
        if child_pid is not None and psutil.pid_exists(child_pid):
            psutil.Process(child_pid).kill()
