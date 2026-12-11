"""
Regression tests for the heartbeat process's lifecycle.

The heartbeat must not re-import the user's handler, and it must exit once its
worker dies, however the worker dies and whatever the heartbeat is doing then.

Python 3.14 changed the default multiprocessing start method on Linux from
"fork" to "forkserver". Under forkserver (and spawn) the child re-imports the
parent's __main__ module as __mp_main__. Serverless handler scripts call
runpod.serverless.start() at module level, so the ping child re-ran the user's
module, tried to start another process during bootstrapping, crashed, and never
sent a ping. The worker then looked dead to the platform.

The re-import test forces "forkserver" as the default start method so it
reproduces the 3.14 behavior on every supported Python version.
"""

import contextlib
import http.server
import multiprocessing
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time

import psutil
import pytest

from tests.process_guard import is_alive, kill_if_running

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Serverless workers run on Linux; fork is only used there.",
)
posix_only = pytest.mark.skipif(
    os.name != "posix", reason="needs POSIX reparenting of orphans"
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


# A worker that starts its heartbeat, writes the ping process's pid, and keeps
# running so a test can kill it. What the ping process is doing when the worker
# dies depends on the test's ping interval and ping server.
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
# Under forkserver the forkserver, not the worker, is the child's OS parent.
# The child reports whether it thinks its worker has exited.
FORKSERVER_LIVENESS_SCRIPT = textwrap.dedent(
    """
    import multiprocessing

    from runpod.serverless.modules.rp_ping import _worker_exited


    def report(conn):
        conn.send(_worker_exited(multiprocessing.parent_process(), 0))


    if __name__ == "__main__":
        ctx = multiprocessing.get_context("forkserver")
        receiver, sender = ctx.Pipe(duplex=False)
        child = ctx.Process(target=report, args=(sender,))
        child.start()
        print(receiver.recv())
        child.join()
    """
)
# A forkserver child that watches its worker the way the heartbeat does and
# exits once the worker is gone.
FORKSERVER_WATCHER_SCRIPT = textwrap.dedent(
    """
    import multiprocessing
    import os
    import time

    from runpod.serverless.modules.rp_ping import _worker_exited


    def watch():
        worker = multiprocessing.parent_process()
        while not _worker_exited(worker, 1):
            pass


    if __name__ == "__main__":
        ctx = multiprocessing.get_context("forkserver")
        child = ctx.Process(target=watch, daemon=True)
        child.start()
        with open(os.environ["CHILD_PID_FILE"], "w", encoding="utf-8") as out:
            out.write(str(child.pid))
        time.sleep(float(os.environ["HOLD_SECONDS"]))
    """
)
needs_forkserver = pytest.mark.skipif(
    "forkserver" not in multiprocessing.get_all_start_methods(),
    reason="needs the forkserver start method",
)
LONG_PING_INTERVAL_MS = "600000"
# Under one second: PING_INTERVAL rounds down to zero, so the ping request
# gets timeout=0, which requests rejects with ValueError.
SUB_SECOND_PING_INTERVAL_MS = "500"
CHILD_EXIT_WAIT_SECONDS = 5
# How far the simulated system clock step moves wall-clock times.
CLOCK_STEP_SECONDS = 3600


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
    from runpod.serverless.modules import worker_state

    monkeypatch.setattr(worker_state.sys, "platform", "darwin")
    expected = multiprocessing.get_context().get_start_method()
    assert worker_state.ping_process_context().get_start_method() == expected


def _wait_for_exit(proc, timeout):
    """True once `proc` has exited. An unreaped zombie counts as exited: in a
    container whose PID 1 does not reap orphans, it never disappears."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_alive(proc):
            return True
        time.sleep(0.1)
    return False


class _VanishedProcess:
    """A process that exited before its pid could be looked up. Reads as
    exited to is_alive() and kill_if_running(), as a reaped process does."""

    def __init__(self, pid):
        self.pid = pid

    def status(self):
        raise psutil.NoSuchProcess(self.pid)

    def kill(self):
        raise psutil.NoSuchProcess(self.pid)


def _lookup(pid):
    try:
        return psutil.Process(pid)
    except psutil.NoSuchProcess:
        return _VanishedProcess(pid)


def _read_processes(path, timeout):
    """The processes whose pids the worker wrote to `path`. Held as
    psutil.Process objects so cleanup can never act on a reused pid; a pid
    that is gone by the lookup is held as already exited."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            text = path.read_text(encoding="utf-8").split()
            if text:
                return [_lookup(int(pid)) for pid in text]
        time.sleep(0.1)
    raise AssertionError(f"worker never wrote {path.name}")


def test_read_processes_treats_a_vanished_pid_as_exited(tmp_path):
    """A sub-second heartbeat can exit after its pid is written and before
    the test looks it up. That is an exit, not a lookup failure; the
    processes still running keep real handles."""
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait(timeout=SHUTDOWN_WAIT_SECONDS)
    me = psutil.Process()
    pid_file = tmp_path / "child.pid"
    pid_file.write_text(f"{gone.pid} {me.pid}", encoding="utf-8")

    vanished, survivor = _read_processes(pid_file, SHUTDOWN_WAIT_SECONDS)

    assert _wait_for_exit(vanished, 0.1)
    assert kill_if_running(vanished) is False
    assert survivor == me


def _stop(processes):
    for proc in processes:
        kill_if_running(proc)


def _ping_env(ping_server, interval_ms):
    port = ping_server.server_address[1]
    return {
        "RUNPOD_AI_API_KEY": "test-key",
        "RUNPOD_POD_ID": "test-pod",
        "RUNPOD_PING_INTERVAL": interval_ms,
        "RUNPOD_WEBHOOK_PING": f"http://127.0.0.1:{port}/ping/$RUNPOD_POD_ID",
    }


class _Worker:
    """A running worker script and the child processes it reported."""

    def __init__(self, proc, child_pid_file):
        self.proc = proc
        self.children = []
        self._child_pid_file = child_pid_file

    def read_children(self):
        """Wait for the pids the worker writes; cleanup stops these processes."""
        self.children = _read_processes(self._child_pid_file, PING_WAIT_SECONDS)
        return self.children

    def kill(self):
        self.proc.kill()
        self.proc.wait(timeout=SHUTDOWN_WAIT_SECONDS)


@contextlib.contextmanager
def _running_worker(tmp_path, script, env=None):
    """Run `script` as a worker process; on exit, kill it and every child it
    reported, whichever of them are still running."""
    worker_file = tmp_path / "worker.py"
    worker_file.write_text(script, encoding="utf-8")
    child_pid_file = tmp_path / "child.pid"
    proc = subprocess.Popen(
        [sys.executable, str(worker_file)],
        cwd=tmp_path,
        env={
            **os.environ,
            "CHILD_PID_FILE": str(child_pid_file),
            "HOLD_SECONDS": str(PING_WAIT_SECONDS * 4),
            **(env or {}),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    worker = _Worker(proc, child_pid_file)
    try:
        yield worker
    finally:
        proc.kill()
        _stop(worker.children)


def test_heartbeat_exits_when_worker_is_killed(tmp_path, ping_server):
    """A hard-killed worker skips atexit, so nothing terminates its daemon
    ping child. The child must notice on its own, or it keeps reporting a
    dead worker as alive."""
    env = _ping_env(ping_server, LONG_PING_INTERVAL_MS)
    with _running_worker(tmp_path, KILLED_WORKER_SCRIPT, env) as worker:
        assert _wait_for_ping(PING_WAIT_SECONDS), "heartbeat never pinged"
        (child,) = worker.read_children()
        worker.kill()

        assert _wait_for_exit(child, CHILD_EXIT_WAIT_SECONDS), (
            "ping process outlived the killed worker"
        )


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_heartbeat_exits_when_worker_dies_with_a_forked_child(tmp_path, ping_server):
    """A child the worker forks inherits the worker's end of the heartbeat's
    sentinel pipe, so the sentinel never fires when only the worker dies. The
    heartbeat must still notice it has been orphaned."""
    env = _ping_env(ping_server, LONG_PING_INTERVAL_MS)
    with _running_worker(tmp_path, FORKING_WORKER_SCRIPT, env) as worker:
        assert _wait_for_ping(PING_WAIT_SECONDS), "heartbeat never pinged"
        heartbeat, _forked = worker.read_children()
        worker.kill()

        assert _wait_for_exit(heartbeat, CHILD_EXIT_WAIT_SECONDS), (
            "ping process outlived the killed worker"
        )


def test_heartbeat_exits_when_worker_is_killed_mid_ping(tmp_path, ping_server):
    """A ping endpoint that accepts the request but never answers holds the
    heartbeat in the request for its timeout and every retry. The heartbeat
    must still exit as soon as its worker dies."""
    _PingRecorder.stall = True
    env = _ping_env(ping_server, LONG_PING_INTERVAL_MS)
    with _running_worker(tmp_path, KILLED_WORKER_SCRIPT, env) as worker:
        assert _wait_for_ping(PING_WAIT_SECONDS), "heartbeat never sent a ping"
        (child,) = worker.read_children()
        worker.kill()

        assert _wait_for_exit(child, CHILD_EXIT_WAIT_SECONDS), (
            "ping process stayed in a stalled request after the worker died"
        )


@needs_forkserver
def test_forkserver_child_sees_its_live_worker_as_alive(tmp_path):
    """Under forkserver the child's OS parent is the forkserver, so being
    parented elsewhere must not read as the worker having died."""
    script = tmp_path / "worker.py"
    script.write_text(FORKSERVER_LIVENESS_SCRIPT, encoding="utf-8")

    out = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=PING_WAIT_SECONDS,
    )

    assert out.stdout.strip() == "False", out.stderr


@needs_forkserver
def test_forkserver_child_notices_its_worker_is_killed(tmp_path):
    with _running_worker(tmp_path, FORKSERVER_WATCHER_SCRIPT) as worker:
        (child,) = worker.read_children()
        assert is_alive(child), "watcher exited early"
        worker.kill()

        assert _wait_for_exit(child, CHILD_EXIT_WAIT_SECONDS), (
            "forkserver child outlived the killed worker"
        )


def test_heartbeat_exits_when_worker_is_killed_with_sub_second_interval(
    tmp_path, ping_server
):
    """A sub-second interval makes every ping request fail before it is sent
    and leaves a zero-length wait. The heartbeat must not spin past a dead
    worker."""
    env = _ping_env(ping_server, SUB_SECOND_PING_INTERVAL_MS)
    with _running_worker(tmp_path, KILLED_WORKER_SCRIPT, env) as worker:
        (child,) = worker.read_children()
        worker.kill()

        assert _wait_for_exit(child, CHILD_EXIT_WAIT_SECONDS), (
            "ping process outlived the killed worker"
        )


def _heartbeat_with_worker(monkeypatch, interval, worker_exited):
    from runpod.serverless.modules import rp_ping

    heartbeat = rp_ping.Heartbeat()
    heartbeat.PING_INTERVAL = interval
    monkeypatch.setattr(rp_ping.multiprocessing, "parent_process", object)
    monkeypatch.setattr(rp_ping, "_worker_exited", lambda *_args: worker_exited)
    return heartbeat


def test_zero_length_wait_still_checks_the_worker(monkeypatch):
    heartbeat = _heartbeat_with_worker(monkeypatch, 0, worker_exited=True)

    assert heartbeat._wait_for_next_ping() is False


def test_ping_sender_errors_reach_the_ping_loop(monkeypatch):
    heartbeat = _heartbeat_with_worker(monkeypatch, 1, worker_exited=False)

    def fail():
        raise ValueError("bad timeout")

    monkeypatch.setattr(heartbeat, "_send_ping", fail)

    with pytest.raises(ValueError, match="bad timeout"):
        heartbeat._send_ping_while_worker_runs()


def test_worker_pid_reads_as_running_while_the_worker_runs():
    from runpod.serverless.modules.rp_ping import _find_worker, _process_running

    me = psutil.Process()

    assert _process_running(_find_worker(me.pid, me.create_time())) is True


def test_a_reused_worker_pid_reads_as_exited():
    """A process that took over the dead worker's pid started later than the
    worker did, so it must not pass for the worker."""
    from runpod.serverless.modules.rp_ping import _find_worker, _process_running

    me = psutil.Process()

    assert _process_running(_find_worker(me.pid, me.create_time() - 1)) is False


def test_an_exited_worker_reads_as_exited():
    """The handle found while the worker ran reports its exit."""
    from runpod.serverless.modules.rp_ping import _find_worker, _process_running

    worker = subprocess.Popen([sys.executable, "-c", "pass"])
    proc = _find_worker(worker.pid)
    worker.wait()

    assert _process_running(proc) is False


def test_heartbeat_exits_when_its_worker_pid_is_reused(monkeypatch):
    """The sentinel stays quiet (a forked child holds it open) and the
    worker's pid now belongs to another live process. The heartbeat must
    still see that its own worker is gone."""
    from runpod.serverless.modules import rp_ping

    sentinel, _held_open = multiprocessing.Pipe(duplex=False)
    me = psutil.Process()
    stand_in = type("Worker", (), {"pid": me.pid, "sentinel": sentinel})()
    monkeypatch.setattr(rp_ping.multiprocessing, "parent_process", lambda: stand_in)
    monkeypatch.setattr(rp_ping.Heartbeat, "_send_ping", lambda _self: None)
    monkeypatch.setenv("RUNPOD_PING_INTERVAL", LONG_PING_INTERVAL_MS)

    loop = threading.Thread(
        target=rp_ping.Heartbeat.process_loop,
        kwargs={"worker_started": me.create_time() - 1},
        daemon=True,
    )
    loop.start()
    loop.join(CHILD_EXIT_WAIT_SECONDS)

    assert not loop.is_alive(), "heartbeat kept pinging for a reused pid"


class _StopPinging(Exception):
    """Ends a ping loop that would otherwise keep pinging a live worker."""


def _step_create_time(monkeypatch, started):
    """psutil's wall-clock create_time() moves when the system clock steps."""
    monkeypatch.setattr(
        psutil.Process, "create_time", lambda _proc: started + CLOCK_STEP_SECONDS
    )


def _step_linux_boot_time(monkeypatch, _started):
    """On Linux psutil adds boot_time() (/proc/stat btime) to the process's
    starttime. The kernel moves btime when the system clock steps."""
    stepped = psutil.boot_time() + CLOCK_STEP_SECONDS
    monkeypatch.setattr(psutil._psplatform, "boot_time", lambda: stepped)


@pytest.mark.parametrize(
    "step_clock",
    [
        _step_create_time,
        pytest.param(_step_linux_boot_time, marks=linux_only),
    ],
)
def test_a_clock_step_does_not_stop_pings_for_a_live_worker(monkeypatch, step_clock):
    """The system clock steps after the heartbeat started. The worker still
    runs, so the heartbeat must keep pinging."""
    from runpod.serverless.modules import rp_ping

    sentinel, _held_open = multiprocessing.Pipe(duplex=False)
    me = psutil.Process()
    started = me.create_time()
    stand_in = type("Worker", (), {"pid": me.pid, "sentinel": sentinel})()
    monkeypatch.setattr(rp_ping.multiprocessing, "parent_process", lambda: stand_in)
    monkeypatch.setenv("RUNPOD_PING_INTERVAL", "0")
    pings = []

    def ping(_self):
        pings.append(None)
        if len(pings) == 1:
            step_clock(monkeypatch, started)
            return
        raise _StopPinging

    monkeypatch.setattr(rp_ping.Heartbeat, "_send_ping", ping)

    with pytest.raises(_StopPinging):
        rp_ping.Heartbeat.process_loop(worker_started=started)


@posix_only
@pytest.mark.parametrize(
    "step_clock",
    [
        _step_create_time,
        pytest.param(_step_linux_boot_time, marks=linux_only),
    ],
)
def test_a_clock_step_before_the_startup_check_still_pings(monkeypatch, step_clock):
    """The clock steps between start_ping() reading the worker's create_time()
    and the ping process checking it. The worker, which is the ping process's
    parent, still runs, so the heartbeat must ping."""
    from runpod.serverless.modules import rp_ping

    sentinel, _held_open = multiprocessing.Pipe(duplex=False)
    parent = psutil.Process(os.getppid())
    started = parent.create_time()
    stand_in = type("Worker", (), {"pid": parent.pid, "sentinel": sentinel})()
    monkeypatch.setattr(rp_ping.multiprocessing, "parent_process", lambda: stand_in)
    monkeypatch.setenv("RUNPOD_PING_INTERVAL", "0")

    def ping(_self):
        raise _StopPinging

    monkeypatch.setattr(rp_ping.Heartbeat, "_send_ping", ping)
    step_clock(monkeypatch, started)

    with pytest.raises(_StopPinging):
        rp_ping.Heartbeat.process_loop(worker_started=started)
