"""The session guard reports processes a test run leaves behind."""

import os
import subprocess
import sys
import textwrap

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


@pytest.fixture(name="spawned")
def fixture_spawned():
    """Tracks pids a test starts and kills any still alive afterwards."""
    pids = []
    yield pids
    for pid in pids:
        if psutil.pid_exists(pid):
            psutil.Process(pid).kill()


def _start_orphan(marker, seconds=SLEEP_SECONDS):
    env = {**os.environ, SESSION_MARKER_ENV: marker}
    out = subprocess.run(
        [sys.executable, "-c", ORPHAN_LAUNCHER, str(seconds)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return int(out.stdout.strip())


def test_reports_an_orphan_from_this_session(spawned):
    pid = _start_orphan("session-a")
    spawned.append(pid)

    leaked = leaked_processes("session-a", psutil.Process())

    assert [proc.pid for proc in leaked] == [pid]


def test_ignores_other_sessions(spawned):
    spawned.append(_start_orphan("session-b"))

    assert leaked_processes("session-a", psutil.Process()) == []


def test_ignores_live_children_of_the_session(spawned):
    env = {**os.environ, SESSION_MARKER_ENV: "session-a"}
    child = subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({SLEEP_SECONDS})"], env=env
    )
    spawned.append(child.pid)

    assert leaked_processes("session-a", psutil.Process()) == []

    child.kill()
    child.wait()


def test_reap_kills_and_reports_survivors(spawned):
    pid = _start_orphan("session-a")
    spawned.append(pid)

    reported = reap_leaks("session-a", psutil.Process(), grace_seconds=0.5)

    assert len(reported) == 1
    assert str(pid) in reported[0]
    assert (
        not psutil.pid_exists(pid)
        or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    )


def test_reap_allows_orphans_that_exit_within_grace(spawned):
    spawned.append(_start_orphan("session-a", seconds=0.2))

    assert reap_leaks("session-a", psutil.Process(), grace_seconds=3) == []
