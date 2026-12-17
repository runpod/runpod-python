"""Find processes a test session leaves running after it ends.

Every process a test starts inherits SESSION_MARKER_ENV from the session.
Anything other than the pytest process itself still carrying this session's
marker when the session ends would otherwise run on after the suite: an
orphan whose parent was killed or exited without cleaning up, or a child a
test never stopped.
"""

import time

import psutil

SESSION_MARKER_ENV = "RUNPOD_TEST_SESSION"
POLL_SECONDS = 0.1
KILL_WAIT_SECONDS = 5
# Helper processes multiprocessing starts for the process that uses it. Each
# watches a pipe from its owner and exits once the owner does.
MULTIPROCESSING_HELPERS = (
    "from multiprocessing.resource_tracker import main",
    "from multiprocessing.forkserver import main",
)
# Errors from reading another process's environment or command line. On
# macOS psutil reads both through sysctl(KERN_PROCARGS2), and for a process
# that is exiting its C extension can raise SystemError instead of a
# psutil.Error.
PROC_READ_ERRORS = (psutil.Error, OSError, SystemError)


def _carries_marker(proc: psutil.Process, marker: str) -> bool:
    try:
        return proc.environ().get(SESSION_MARKER_ENV) == marker
    except PROC_READ_ERRORS:
        return False


def _is_helper_of(proc: psutil.Process, root: psutil.Process) -> bool:
    try:
        if proc.ppid() != root.pid:
            return False
        command = " ".join(proc.cmdline())
    except PROC_READ_ERRORS:
        return False
    return any(helper in command for helper in MULTIPROCESSING_HELPERS)


def leaked_processes(marker: str, root: psutil.Process) -> list[psutil.Process]:
    """Processes carrying `marker`, orphaned or not, other than `root` and the
    multiprocessing helpers it owns (they exit with it)."""
    return [
        proc
        for proc in psutil.process_iter()
        if proc.pid != root.pid
        and _carries_marker(proc, marker)
        and not _is_helper_of(proc, root)
    ]


def _running_leaks(marker: str, root: psutil.Process) -> list[psutil.Process]:
    return [proc for proc in leaked_processes(marker, root) if is_alive(proc)]


def is_alive(proc: psutil.Process) -> bool:
    """True while `proc` runs. A zombie has exited even if nobody reaped it."""
    try:
        return proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return proc.is_running()


def kill_if_running(proc: psutil.Process) -> bool:
    """SIGKILL `proc`; False if it had already exited.

    POSIX accepts a signal to a zombie, so a process that exited after the
    caller last looked is checked again here, right before the kill. An
    exited orphan is a zombie until init reaps it, so the check can also
    pass just before the reap and the kill then finds no process; psutil
    raises NoSuchProcess for that, and when the pid now belongs to a newer
    process, so the kill never reaches a stranger. Other errors (e.g.
    AccessDenied) propagate: the process may still run.
    """
    if not is_alive(proc):
        return False
    try:
        proc.kill()
    except psutil.NoSuchProcess:
        return False
    return True


def _describe(proc: psutil.Process) -> str:
    try:
        return f"pid {proc.pid}: {' '.join(proc.cmdline())}"
    except PROC_READ_ERRORS:
        return f"pid {proc.pid}"


def reap_leaks(marker: str, root: psutil.Process, grace_seconds: float) -> list[str]:
    """Kill leaked processes still alive after `grace_seconds`; describe them.

    The grace period lets processes that are already shutting down (a ping
    process noticing its worker died) exit on their own. Every poll rescans,
    so a process orphaned during the grace period (a worker exits and leaves
    its ping process behind) is still found; the last scan runs at or after
    the deadline. An empty scan does not end the wait: a thread of `root`
    can still start a marked process later in the grace period.
    """
    deadline = time.monotonic() + grace_seconds
    leaked = _running_leaks(marker, root)
    while time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
        leaked = _running_leaks(marker, root)

    reported = []
    for proc in leaked:
        description = _describe(proc)
        try:
            if not kill_if_running(proc):
                # exited on its own after the last scan: not a leak
                continue
        except psutil.Error:
            # Kill failed (e.g. AccessDenied) but the process may still run,
            # so it stays in the report instead of being dropped.
            pass
        reported.append(description)
    psutil.wait_procs(leaked, timeout=KILL_WAIT_SECONDS)
    return reported
