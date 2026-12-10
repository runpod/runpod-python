"""The session guard reports processes a test run leaves behind."""

import os
import subprocess
import sys
import textwrap
import uuid

import psutil
import pytest

from tests.process_guard import SESSION_MARKER_ENV, leaked_processes, reap_leaks

SLEEP_SECONDS = 30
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


@pytest.fixture(name="spawned")
def fixture_spawned():
    """Tracks pids a test starts and kills any still alive afterwards."""
    pids = []
    yield pids
    for pid in pids:
        if psutil.pid_exists(pid):
            psutil.Process(pid).kill()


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


def test_ignores_live_children_of_the_session(spawned, marker):
    env = {**os.environ, SESSION_MARKER_ENV: marker}
    child = subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({SLEEP_SECONDS})"], env=env
    )
    spawned.append(child.pid)

    assert leaked_processes(marker, psutil.Process()) == []

    child.kill()
    child.wait()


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
