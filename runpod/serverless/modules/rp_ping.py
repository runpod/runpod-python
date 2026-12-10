"""
This module defines the Heartbeat class.
The heartbeat is responsible for sending periodic pings to the Runpod server.
"""

import multiprocessing
import multiprocessing.connection
import os
import threading
import time

import psutil
import requests
from urllib3.util.retry import Retry

from runpod.http_client import SyncClientSession
from runpod.serverless.modules.rp_logger import RunPodLogger
from runpod.serverless.modules.worker_state import WORKER_ID, ping_process_context
from runpod.version import __version__ as runpod_version

log = RunPodLogger()

# Longest the ping process goes without checking that its worker still runs.
WORKER_CHECK_SECONDS = 1
# How often the ping process checks its worker while a ping request is open.
SEND_CHECK_SECONDS = 0.1


def _worker_exited(worker, timeout: float, started: float | None = None) -> bool:
    """
    Waits up to `timeout` seconds on the worker's sentinel. True if it exited.

    A child the worker forks inherits the worker's end of the sentinel pipe,
    so the sentinel stays quiet while such a child lives on. Checking the
    worker's pid catches that case. The pid is checked directly rather than
    compared with os.getppid(): under forkserver the ping process's OS parent
    is the forkserver, not the worker. `started` is the worker's psutil
    create_time(); with it, a later process that reuses the pid does not pass
    for the worker.
    """
    if multiprocessing.connection.wait([worker.sentinel], timeout):
        return True
    return not _pid_running(worker.pid, started)


def _pid_running(pid: int, started: float | None = None) -> bool:
    """
    True while `pid` runs and, if `started` is given, was created at
    `started`. A zombie has exited even if nobody reaped it.
    """
    try:
        proc = psutil.Process(pid)
        if started is not None and proc.create_time() != started:
            return False
        return proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return psutil.pid_exists(pid)


class Heartbeat:
    """Sends heartbeats to the Runpod server."""

    _process_started = False

    def __init__(self, pool_connections=10, retries=3) -> None:
        """
        Initializes the Heartbeat class.
        """
        self.PING_URL = os.environ.get("RUNPOD_WEBHOOK_PING", "PING_NOT_SET")
        self.PING_URL = self.PING_URL.replace("$RUNPOD_POD_ID", WORKER_ID)
        self.PING_INTERVAL = int(os.environ.get("RUNPOD_PING_INTERVAL", 10000)) // 1000

        # In-progress job-id snapshot, injected by the main process at start.
        self._mirror = None
        # The worker's psutil create_time(), injected by the main process at
        # start, so a process that reuses the worker's pid is not mistaken for it.
        self._worker_started = None

        # Create a new HTTP session
        self._session = SyncClientSession()
        self._session.headers.update(
            {"Authorization": os.environ.get("RUNPOD_AI_API_KEY", "")}
        )

        retry_strategy = Retry(
            total=retries,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
            backoff_factor=1,
        )

        adapter = requests.adapters.HTTPAdapter(
            pool_connections=pool_connections,
            pool_maxsize=pool_connections,
            max_retries=retry_strategy,
        )
        self._session.mount("http://", adapter)
        self._session.mount("https://", adapter)

    @staticmethod
    def process_loop(mirror=None, test=False, worker_started=None):
        """
        Static helper to run the ping loop in a separate process.
        Creates a new Heartbeat instance to avoid pickling issues.
        """
        hb = Heartbeat()
        hb._mirror = mirror
        hb._worker_started = worker_started
        hb.ping_loop(test)

    def start_ping(self, mirror=None, test=False):
        """
        Sends heartbeat pings to the Runpod server in a separate process.
        """
        if not os.environ.get("RUNPOD_AI_API_KEY"):
            log.debug("Not deployed on Runpod serverless, pings will not be sent.")
            return

        if not os.environ.get("RUNPOD_POD_ID"):
            log.info("Not running on Runpod, pings will not be sent.")
            return

        if (not self.PING_URL) or self.PING_URL == "PING_NOT_SET":
            log.error("Ping URL not set, cannot start ping.")
            return

        if not Heartbeat._process_started:
            # Taken before the ping process starts, while this worker surely runs.
            worker_started = psutil.Process().create_time()
            process = ping_process_context().Process(
                target=Heartbeat.process_loop, args=(mirror, test, worker_started)
            )
            process.daemon = True
            process.start()
            Heartbeat._process_started = True

    def ping_loop(self, test=False):
        """
        Sends heartbeat pings to the Runpod server until interrupted.
        """
        while True:
            worker_alive = self._send_ping_while_worker_runs()
            if worker_alive:
                worker_alive = self._wait_for_next_ping()
            if test or not worker_alive:
                return

    def _send_ping_while_worker_runs(self) -> bool:
        """
        Sends one ping. Returns False if the worker exits before it finishes.

        A ping endpoint that accepts the request but never answers would hold
        the ping process in the request for its timeout and every retry, long
        after the worker is gone. The request runs on a daemon thread while the
        ping process keeps watching the worker; if the worker exits first, the
        request is abandoned and dies with the process.

        An error the request raises on that thread is re-raised here, so it
        ends the ping process as it would without the thread.
        """
        worker = multiprocessing.parent_process()
        if worker is None:
            self._send_ping()
            return True
        errors = []

        def send():
            try:
                self._send_ping()
            except Exception as err:  # re-raised on the ping process below
                errors.append(err)

        sender = threading.Thread(target=send, name="runpod-ping", daemon=True)
        sender.start()
        while True:
            sender.join(SEND_CHECK_SECONDS)
            if _worker_exited(worker, 0, self._worker_started):
                return False
            if sender.is_alive():
                continue
            if errors:
                raise errors[0]
            return True

    def _wait_for_next_ping(self) -> bool:
        """
        Waits one ping interval. Returns False if the worker process is gone.

        The ping process is a daemon, which multiprocessing only terminates
        from the worker's atexit hooks. A worker that is hard-killed (SIGKILL,
        the OOM killer, an unhandled SIGTERM) never runs them, so the ping
        process watches the worker's sentinel instead of sleeping and exits as
        soon as the worker does. Run in-process (no parent), it just sleeps.

        A child the worker forks inherits the worker's end of the sentinel
        pipe, so the sentinel alone misses a worker that dies while such a
        child lives on. The wait is split into slices of at most
        WORKER_CHECK_SECONDS, and after each slice the ping process checks
        whether the worker's pid still runs. The worker is checked at least
        once, even when the interval is zero.
        """
        worker = multiprocessing.parent_process()
        if worker is None:
            time.sleep(self.PING_INTERVAL)
            return True
        deadline = time.monotonic() + self.PING_INTERVAL
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            if _worker_exited(
                worker, min(remaining, WORKER_CHECK_SECONDS), self._worker_started
            ):
                return False
            if remaining == 0:
                return True

    def _send_ping(self):
        """
        Sends a heartbeat to the Runpod server.
        """
        job_ids = self._mirror.get() if self._mirror is not None else None
        ping_params = {"job_id": job_ids, "runpod_version": runpod_version}

        try:
            result = self._session.get(
                self.PING_URL, params=ping_params, timeout=self.PING_INTERVAL * 2
            )

            log.debug(
                f"Heartbeat Sent | URL: {result.url} | Status: {result.status_code}"
            )
        except requests.RequestException as err:
            log.error(f"Ping Request Error: {err}, attempting to restart ping.")
