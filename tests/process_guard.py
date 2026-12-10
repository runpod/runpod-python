"""Find processes a test session leaves running after it ends.

Every process a test starts inherits SESSION_MARKER_ENV from the session.
Anything still carrying this session's marker at the end that is no longer a
descendant of the pytest process has been orphaned (its parent was killed or
exited without cleaning up), and would otherwise run on after the suite.
"""

import time

import psutil

SESSION_MARKER_ENV = "RUNPOD_TEST_SESSION"
POLL_SECONDS = 0.1
KILL_WAIT_SECONDS = 5


def _carries_marker(proc: psutil.Process, marker: str) -> bool:
    try:
        return proc.environ().get(SESSION_MARKER_ENV) == marker
    except (psutil.Error, OSError):
        return False


def leaked_processes(marker: str, root: psutil.Process) -> list[psutil.Process]:
    """Processes carrying `marker` that are neither `root` nor its descendants."""
    attached = {root.pid} | {child.pid for child in root.children(recursive=True)}
    return [
        proc
        for proc in psutil.process_iter()
        if proc.pid not in attached and _carries_marker(proc, marker)
    ]


def is_alive(proc: psutil.Process) -> bool:
    """True while `proc` runs. A zombie has exited even if nobody reaped it."""
    try:
        return proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return proc.is_running()


def _describe(proc: psutil.Process) -> str:
    try:
        return f"pid {proc.pid}: {' '.join(proc.cmdline())}"
    except psutil.Error:
        return f"pid {proc.pid}"


def reap_leaks(marker: str, root: psutil.Process, grace_seconds: float) -> list[str]:
    """Kill leaked processes still alive after `grace_seconds`; describe them.

    The grace period lets orphans that are already shutting down (a ping
    process noticing its worker died) exit on their own.
    """
    deadline = time.monotonic() + grace_seconds
    leaked = leaked_processes(marker, root)
    while leaked and time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
        leaked = [proc for proc in leaked if is_alive(proc)]

    reported = []
    for proc in leaked:
        reported.append(_describe(proc))
        try:
            proc.kill()
        except psutil.Error:
            continue
    psutil.wait_procs(leaked, timeout=KILL_WAIT_SECONDS)
    return reported
