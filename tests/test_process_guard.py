"""The session guard reports processes a test run leaves behind."""

import contextlib
import os
import subprocess
import sys
import textwrap
import threading
import time
import uuid

import psutil
import pytest

from tests import process_guard
from tests.process_guard import (
    SESSION_MARKER_ENV,
    kill_if_running,
    leaked_processes,
    reap_leaks,
)

SLEEP_SECONDS = 30
SLEEPER = "import time, sys; time.sleep(float(sys.argv[1]))"
# Starts a sleeper and exits at once, so the sleeper is orphaned the way a
# worker's ping process is when a test kills the worker.
ORPHAN_LAUNCHER = textwrap.dedent(
    """
    import subprocess
    import sys

    # detached stdio: holding the launcher's pipe would make the caller wait
    sleeper = subprocess.Popen(
        [sys.executable, "-c", "import time, sys; time.sleep(float(sys.argv[1]))", sys.argv[1]],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    print(sleeper.pid)
    """
)
# Starts an orphan that forks a child and never reaps it. The child exits
# shortly after discovery and stays a zombie for as long as its parent runs.
ZOMBIE_LAUNCHER = textwrap.dedent(
    """
    import subprocess
    import sys

    parent = subprocess.Popen(
        [sys.executable, "-c", sys.argv[1], sys.argv[2]],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    print(parent.stdout.readline().decode().strip())
    """
)
NON_REAPING_PARENT = textwrap.dedent(
    """
    import os
    import sys
    import time

    child = os.fork()
    if child == 0:
        time.sleep(float(sys.argv[1]))
        os._exit(0)
    print(os.getpid(), child, flush=True)
    time.sleep(30)
    """
)
ZOMBIE_CHILD_SECONDS = 0.5
# Waits, then orphans a sleeper by exiting: a worker that dies after the
# reaper's first scan and leaves its ping process behind.
DELAYED_ORPHAN_LAUNCHER = (
    "import time, sys; time.sleep(float(sys.argv[2]))\n" + ORPHAN_LAUNCHER
)
LAUNCH_DELAY_SECONDS = 0.5
KILL_WAIT_SECONDS = 5
# A session root that has started multiprocessing's helper processes, which
# exit on their own once the root does, then reaps its own leaks.
HELPER_OWNING_ROOT = textwrap.dedent(
    """
    import multiprocessing
    import sys
    from multiprocessing import resource_tracker

    import psutil

    from tests.process_guard import reap_leaks

    if __name__ == "__main__":
        resource_tracker.ensure_running()
        if sys.platform != "win32":
            multiprocessing.get_context("forkserver").Process(target=int).start()
        print(reap_leaks(sys.argv[1], psutil.Process(), grace_seconds=0.5))
    """
)


@pytest.fixture(name="spawned")
def fixture_spawned():
    """Tracks pids a test starts and kills any still alive afterwards."""
    pids = []
    yield pids
    for pid in pids:
        try:
            proc = psutil.Process(pid)
        except psutil.NoSuchProcess:
            continue  # exited and reaped: nothing to stop
        kill_if_running(proc)


@pytest.fixture(name="marker")
def fixture_marker():
    """A marker unique to this test, so concurrent runs never see each other."""
    return uuid.uuid4().hex


def _launch(marker, *args):
    env = {**os.environ, SESSION_MARKER_ENV: marker}
    return subprocess.run(
        [sys.executable, "-c", *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()


def _start_orphan(marker, seconds=SLEEP_SECONDS):
    (pid,) = _launch(marker, ORPHAN_LAUNCHER, str(seconds))
    return int(pid)


def test_reports_an_orphan_from_this_session(spawned, marker):
    pid = _start_orphan(marker)
    spawned.append(pid)

    leaked = leaked_processes(marker, psutil.Process())

    assert [proc.pid for proc in leaked] == [pid]


def test_ignores_other_sessions(spawned, marker):
    spawned.append(_start_orphan(uuid.uuid4().hex))

    assert leaked_processes(marker, psutil.Process()) == []


def test_reap_kills_live_children_of_the_session(spawned, marker):
    """A child pytest still holds at session end would outlive pytest."""
    env = {**os.environ, SESSION_MARKER_ENV: marker}
    child = subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({SLEEP_SECONDS})"], env=env
    )
    spawned.append(child.pid)

    reported = reap_leaks(marker, psutil.Process(), grace_seconds=0.5)

    assert len(reported) == 1
    assert str(child.pid) in reported[0]
    assert child.wait(timeout=KILL_WAIT_SECONDS) is not None


def test_reap_finds_orphans_left_during_grace(spawned, marker):
    """A worker that exits during the grace period orphans its ping process
    then; the reaper must still find it."""
    env = {**os.environ, SESSION_MARKER_ENV: marker}
    worker = subprocess.Popen(
        [
            sys.executable,
            "-c",
            DELAYED_ORPHAN_LAUNCHER,
            str(SLEEP_SECONDS),
            str(LAUNCH_DELAY_SECONDS),
        ],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    )
    spawned.append(worker.pid)

    reported = reap_leaks(marker, psutil.Process(), grace_seconds=3)

    orphan_pid = int(worker.communicate(timeout=KILL_WAIT_SECONDS)[0].strip())
    spawned.append(orphan_pid)
    assert len(reported) == 1
    assert str(orphan_pid) in reported[0]


def test_reap_finds_children_started_after_an_empty_scan(spawned, marker):
    """The first scan can find nothing while a session thread is about to
    start a child; an empty scan must not end the grace period."""
    env = {**os.environ, SESSION_MARKER_ENV: marker}
    started = []

    def start_child():
        time.sleep(LAUNCH_DELAY_SECONDS)
        child = subprocess.Popen(
            [sys.executable, "-c", f"import time; time.sleep({SLEEP_SECONDS})"],
            env=env,
        )
        started.append(child)
        spawned.append(child.pid)

    launcher = threading.Thread(target=start_child)
    launcher.start()
    try:
        reported = reap_leaks(marker, psutil.Process(), grace_seconds=3)
    finally:
        launcher.join()

    (child,) = started
    assert len(reported) == 1
    assert str(child.pid) in reported[0]
    assert child.wait(timeout=KILL_WAIT_SECONDS) is not None


def test_reap_kills_and_reports_survivors(spawned, marker):
    pid = _start_orphan(marker)
    spawned.append(pid)

    reported = reap_leaks(marker, psutil.Process(), grace_seconds=0.5)

    assert len(reported) == 1
    assert str(pid) in reported[0]
    assert (
        not psutil.pid_exists(pid)
        or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    )


def test_reap_allows_orphans_that_exit_within_grace(spawned, marker):
    spawned.append(_start_orphan(marker, seconds=0.2))

    assert reap_leaks(marker, psutil.Process(), grace_seconds=3) == []


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_reap_treats_an_unreaped_zombie_as_exited(spawned, marker):
    parent_pid, zombie_pid = (
        int(pid)
        for pid in _launch(
            marker, ZOMBIE_LAUNCHER, NON_REAPING_PARENT, str(ZOMBIE_CHILD_SECONDS)
        )
    )
    spawned.extend([zombie_pid, parent_pid])

    reported = reap_leaks(marker, psutil.Process(), grace_seconds=3)

    assert len(reported) == 1
    assert str(parent_pid) in reported[0]


def test_reap_ignores_multiprocessing_helpers_of_the_root(tmp_path, marker):
    """The resource tracker and forkserver live as long as the process that
    started them and exit with it, so they are not leaks."""
    script = tmp_path / "root.py"
    script.write_text(HELPER_OWNING_ROOT, encoding="utf-8")
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {**os.environ, SESSION_MARKER_ENV: marker, "PYTHONPATH": repo_root}

    out = subprocess.run(
        [sys.executable, str(script), marker],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=KILL_WAIT_SECONDS * 2,
    )

    assert out.stdout.strip() == "[]", out.stderr


def test_reap_omits_a_process_that_exits_before_the_kill(monkeypatch, marker):
    """A process found by the last scan can exit before it is killed. It left
    on its own, so it must not be reported as killed."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    gone = psutil.Process(child.pid)
    child.wait(timeout=KILL_WAIT_SECONDS)
    monkeypatch.setattr(process_guard, "_running_leaks", lambda *_args: [gone])

    assert reap_leaks(marker, psutil.Process(), grace_seconds=0) == []


class _ProcArgsUnreadable(psutil.Process):
    """A process whose argument block cannot be read. On macOS psutil reads
    both environ and cmdline through sysctl(KERN_PROCARGS2); for a process
    that is exiting the C extension raises SystemError instead of a
    psutil.Error."""

    def _unreadable(self):
        try:
            raise PermissionError(13, "force permission denied")
        except PermissionError as error:
            raise SystemError(
                "<built-in function proc_environ> returned a result with an exception set"
            ) from error

    def environ(self):
        self._unreadable()

    def cmdline(self):
        self._unreadable()


def test_leak_scan_skips_a_process_whose_environment_is_unreadable(monkeypatch, marker):
    """An unreadable process cannot be shown to carry the marker, so the scan
    skips it instead of failing the session."""
    unreadable = _ProcArgsUnreadable(os.getppid())
    monkeypatch.setattr(psutil, "process_iter", lambda: iter([unreadable]))

    assert leaked_processes(marker, psutil.Process()) == []


class _CmdlineUnreadable(_ProcArgsUnreadable):
    """A process whose environment reads but whose command line raises
    SystemError, as when it starts exiting between the two reads."""

    environ = psutil.Process.environ


def test_leak_scan_keeps_a_child_whose_command_line_is_unreadable(monkeypatch, marker):
    """A marked child of the root whose command line cannot be read cannot be
    shown to be a multiprocessing helper, so it stays a leak candidate."""
    env = {**os.environ, SESSION_MARKER_ENV: marker}
    child = subprocess.Popen(
        [sys.executable, "-c", SLEEPER, str(SLEEP_SECONDS)], env=env
    )
    try:
        root = psutil.Process()
        leak = _CmdlineUnreadable(child.pid)
        assert leak.ppid() == root.pid
        monkeypatch.setattr(psutil, "process_iter", lambda: iter([leak]))

        assert leaked_processes(marker, root) == [leak]
    finally:
        child.kill()
        child.wait(timeout=KILL_WAIT_SECONDS)


def test_reap_reports_a_leak_whose_command_line_is_unreadable(
    monkeypatch, spawned, marker
):
    """A leak whose command line cannot be read is still killed and reported,
    by pid."""
    pid = _start_orphan(marker)
    spawned.append(pid)
    leak = _ProcArgsUnreadable(pid)
    monkeypatch.setattr(process_guard, "_running_leaks", lambda *_args: [leak])

    assert reap_leaks(marker, psutil.Process(), grace_seconds=0) == [f"pid {pid}"]
    assert not process_guard.is_alive(leak)


def _exited_unreaped_child():
    """A child that has exited but that this process has not reaped, so it
    stays a zombie: an orphan between exiting and init reaping it."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    proc = psutil.Process(child.pid)
    deadline = time.monotonic() + KILL_WAIT_SECONDS
    while proc.status() != psutil.STATUS_ZOMBIE:
        assert time.monotonic() < deadline, "child never exited"
        time.sleep(0.05)
    return child, proc


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs POSIX zombies")
def test_kill_if_running_treats_a_zombie_as_exited():
    """POSIX lets a zombie be signalled, so the kill alone cannot tell that
    it already exited."""
    child, zombie = _exited_unreaped_child()
    try:
        assert kill_if_running(zombie) is False
    finally:
        child.wait(timeout=KILL_WAIT_SECONDS)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs POSIX zombies")
def test_reap_omits_a_process_that_turns_zombie_after_the_last_scan(
    monkeypatch, marker
):
    """The last scan found the process running; it exits before the kill
    and nobody has reaped it yet. It left on its own: not a leak."""
    child, zombie = _exited_unreaped_child()
    monkeypatch.setattr(process_guard, "_running_leaks", lambda *_args: [zombie])
    try:
        assert reap_leaks(marker, psutil.Process(), grace_seconds=0) == []
    finally:
        child.wait(timeout=KILL_WAIT_SECONDS)


def test_kill_if_running_kills_a_live_process():
    child = subprocess.Popen([sys.executable, "-c", SLEEPER, str(SLEEP_SECONDS)])
    try:
        assert kill_if_running(psutil.Process(child.pid)) is True
        assert child.wait(timeout=KILL_WAIT_SECONDS) != 0
    finally:
        child.kill()


def test_kill_if_running_treats_a_reaped_process_as_gone():
    """An orphan that exited is a zombie until init reaps it, so a pid check
    can pass just before the reap and the kill then finds no process. That
    is the process having exited, not a cleanup failure."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    gone = psutil.Process(child.pid)
    child.wait(timeout=KILL_WAIT_SECONDS)

    assert kill_if_running(gone) is False


LEAKY_TEST = textwrap.dedent(
    """
    import subprocess
    import sys


    def test_leaves_a_sleeper(tmp_path_factory):
        sleeper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        with open({pid_file!r}, "w") as out:
            out.write(str(sleeper.pid))
    """
)
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


CRASHING_TEST = textwrap.dedent(
    """
    import os


    def test_kills_its_worker():
        os._exit(1)
    """
)


def _run_pytest(tmp_path, workers):
    """Run pytest on tmp_path with the suite's conftest loaded as a plugin."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    env = {**os.environ, "PYTHONPATH": REPO_ROOT}
    env.pop(SESSION_MARKER_ENV, None)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "tests.conftest",
            "-p",
            "no:cacheprovider",
            "-n",
            workers,
            str(tmp_path),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize("workers", ["0", "1"])
def test_session_fails_when_a_test_leaks_a_process(tmp_path, workers):
    """The guard fails the run whether the suite runs in one process or in
    xdist workers, whose exit status does not reach the controller."""
    pid_file = tmp_path / "sleeper.pid"
    (tmp_path / "test_leak.py").write_text(LEAKY_TEST.format(pid_file=str(pid_file)))
    try:
        run = _run_pytest(tmp_path, workers)
    finally:
        if pid_file.exists():
            # The leaked process may already have exited; nothing left to kill.
            with contextlib.suppress(psutil.NoSuchProcess):
                kill_if_running(psutil.Process(int(pid_file.read_text())))

    assert run.returncode == pytest.ExitCode.TESTS_FAILED, run.stdout + run.stderr
    assert "processes left running after the test session" in run.stdout


def test_crashed_xdist_worker_is_reported_as_a_test_failure(tmp_path):
    """A crashed worker sends no workeroutput; the guard must not turn the
    crash into an internal error that hides which test killed the worker."""
    (tmp_path / "test_crash.py").write_text(CRASHING_TEST)

    run = _run_pytest(tmp_path, "1")

    output = run.stdout + run.stderr
    assert "INTERNALERROR" not in output, output
    assert run.returncode == pytest.ExitCode.TESTS_FAILED, output
    assert "test_kills_its_worker" in run.stdout
