"""
runpod | serverless | rp_scale.py
Provides the functionality for scaling the runpod serverless worker.
"""

import asyncio
import inspect
import json
import os
import signal
import sys
import traceback
from typing import Any

from ...http_client import AsyncClientSession, ClientSession, TooManyRequests
from .rp_http import send_result
from .rp_job import _job_stop_url, get_job, get_stop_signals, handle_job
from .rp_logger import RunPodLogger, _reset_batch_id, _set_batch_id
from .rp_prestart import (
    build_prestart_cancelled_payload,
    get_prestart_hooks,
    run_prestart_phase,
)
from .worker_state import IS_LOCAL_TEST, JobsProgress

# Sent with stopPod when a stopped job refreshes its worker.
STOPPED_JOB_ERROR = "Job stopped before it finished; refreshing worker."

log = RunPodLogger()
# If no queued request was ever grabbed, give some time to grab one
# and attach a failure reason, for better UX.
PRESTART_CLAIM_TIMEOUT_SECONDS = 10
# Bound best-effort failure reporting well below the shared 600s HTTP timeout.
PRESTART_FAILURE_REPORT_TIMEOUT_SECONDS = 15
# A job-take costs ~0.5 s with jobs queued, however many it asks for, so a full
# worker waits for every slot to free and takes a full batch. This bounds the
# wait so one long job can't hold the other slots idle, and so set_scale still
# runs as often as it did under the old fixed sleep.
FULL_WAIT_SECONDS = 1
TAKE_AHEAD_ENV = "RUNPOD_TAKE_AHEAD"
# Cap the result uploads that may overlap new work. The shared HTTP client sets
# no connection limit (TCPConnector(limit=0)) and a 600 s timeout, so without a
# ceiling a stalled result endpoint would let a worker retain unbounded results
# and open unbounded connections while it keeps taking jobs. Normal pipelines
# stay well under this; it only applies backpressure to a persistently slow
# result endpoint.
MAX_PENDING_RESULT_UPLOADS = 50


def _handle_uncaught_exception(exc_type, exc_value, exc_traceback):
    exc = traceback.format_exception(exc_type, exc_value, exc_traceback)
    log.error(f"Uncaught exception | {exc}")


def _take_ahead_from(config: dict[str, Any]) -> int:
    """Read the optional number of extra jobs a busy worker may hold."""
    value = config.get("take_ahead")
    if value is None:
        value = os.environ.get(TAKE_AHEAD_ENV, "0")

    try:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise TypeError
        take_ahead = int(value)
    except (TypeError, ValueError):
        log.warn(
            f"JobScaler | Ignoring invalid take_ahead {value!r}; expected an integer >= 0."
        )
        return 0

    if take_ahead < 0:
        log.warn(f"JobScaler | Ignoring negative take_ahead {take_ahead}.")
        return 0

    if take_ahead and config.get("refresh_worker", False):
        log.warn("JobScaler | take_ahead is disabled when refresh_worker is set.")
        return 0

    return take_ahead


def _default_concurrency_modifier(current_concurrency: int) -> int:
    """
    Default concurrency modifier.

    This function returns the current concurrency without any modification.

    Args:
        current_concurrency (int): The current concurrency.

    Returns:
        int: The current concurrency.
    """
    return current_concurrency


class JobScaler:
    """
    Job Scaler. This class is responsible for scaling the number of concurrent requests.
    """

    def __init__(self, config: dict[str, Any]):
        self._shutdown_event = asyncio.Event()
        # Set by get_jobs after queuing so run_jobs dispatches without polling.
        self._jobs_available = asyncio.Event()
        # Set when a job leaves the worker so a full get_jobs re-checks for room.
        self._slot_freed = asyncio.Event()
        # Set when run_jobs dequeues a held job, so intake can refill the buffer
        # only after its previous batch has been dispatched.
        self._job_dequeued = asyncio.Event()
        self._prestart_ready = asyncio.Event()
        self._prestart_succeeded = False
        self._prestart_error: dict[str, Any] | None = None
        # Whether any job-take has returned a request, which decides if a
        # prestart failure still needs to claim one to report itself against.
        self._took_a_request = False
        self._failing_acquired_request = False
        self.current_concurrency = 1
        self.config = config
        self.prestart_hooks = get_prestart_hooks()
        self.job_progress = JobsProgress()  # Cache the singleton instance

        # maps in-progress job ids to their running tasks so individual jobs
        # can be stopped without killing the whole worker
        self.jobs_tasks: dict[str, asyncio.Task[Any]] = {}
        # Jobs whose handler finished and whose result is still being sent.
        # They no longer hold a slot, so the next job-take overlaps the upload.
        self._sending_results: set[str] = set()
        # Jobs cancelled by a stop signal, as opposed to shutdown or teardown.
        self._stopped_jobs: set[str] = set()
        # Stopped jobs now sending stopPod; a repeated stop must not cancel it.
        self._sending_stop_pod: set[str] = set()

        self.stop_signals_fetcher = get_stop_signals
        self.stop_signals_fetcher_timeout = 90

        self.take_ahead = _take_ahead_from(config)
        self._queue_is_deep = False
        self._queued_job_ids: set[str] = set()
        self.jobs_queue = asyncio.Queue(maxsize=self._queue_size())

        self.concurrency_modifier = _default_concurrency_modifier
        self.jobs_fetcher = get_job
        self.jobs_fetcher_timeout = 90
        self.prestart_claim_timeout = PRESTART_CLAIM_TIMEOUT_SECONDS
        self.prestart_failure_report_timeout = PRESTART_FAILURE_REPORT_TIMEOUT_SECONDS
        self.jobs_handler = handle_job

        if concurrency_modifier := config.get("concurrency_modifier"):
            self.concurrency_modifier = concurrency_modifier

        if not IS_LOCAL_TEST:
            # below cannot be changed unless local
            return

        if jobs_fetcher := self.config.get("jobs_fetcher"):
            self.jobs_fetcher = jobs_fetcher

        if jobs_fetcher_timeout := self.config.get("jobs_fetcher_timeout"):
            self.jobs_fetcher_timeout = jobs_fetcher_timeout

        if jobs_handler := self.config.get("jobs_handler"):
            self.jobs_handler = jobs_handler

        if stop_signals_fetcher := self.config.get("stop_signals_fetcher"):
            self.stop_signals_fetcher = stop_signals_fetcher

        if stop_signals_fetcher_timeout := self.config.get(
            "stop_signals_fetcher_timeout"
        ):
            self.stop_signals_fetcher_timeout = stop_signals_fetcher_timeout

    async def set_scale(self):
        self.current_concurrency = self.concurrency_modifier(self.current_concurrency)

        if self.jobs_queue and (self._queue_size() == self.jobs_queue.maxsize):
            # no need to resize
            return

        while self.current_occupancy() > 0 or self._sending_results:
            # not safe to scale while jobs are in flight or results are still
            # uploading: a swapped queue would receive the upload's task_done()
            await asyncio.sleep(1)
            continue

        self.jobs_queue = asyncio.Queue(maxsize=self._queue_size())
        log.debug(
            f"JobScaler.set_scale | New concurrency set to: {self.current_concurrency}"
        )

    def _queue_size(self) -> int:
        return self.current_concurrency + self.take_ahead

    def start(self):
        """
        This is required for the worker to be able to shut down gracefully
        when the user sends a SIGTERM or SIGINT signal. This is typically
        the case when the worker is running in a container.
        """
        sys.excepthook = _handle_uncaught_exception

        try:
            # Register signal handlers for graceful shutdown
            signal.signal(signal.SIGTERM, self.handle_shutdown)
            signal.signal(signal.SIGINT, self.handle_shutdown)
        except ValueError:
            log.warn("Signal handling is only supported in the main thread.")

        # Start the main loop
        # Run forever until the worker is signalled to shut down.
        asyncio.run(self.run())

    def handle_shutdown(self, signum, frame):
        """
        Called when the worker is signalled to shut down.

        This function is called when the worker receives a signal to shut down, such as
        SIGTERM or SIGINT. It sets the shutdown event, which will cause the worker to
        exit its main loop and shut down gracefully.

        Args:
            signum: The signal number that was received.
            frame: The current stack frame.
        """
        log.debug(f"Received shutdown signal: {signum}.")
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.kill_worker()
            return
        # A signal.signal handler does not wake a loop blocked in its selector;
        # call_soon_threadsafe writes to the loop's self-pipe so it does.
        loop.call_soon_threadsafe(self.kill_worker)

    async def run(self):
        """Run prestart and the three persistent request loops concurrently."""
        async with AsyncClientSession() as session:
            # Keep prestart separate so hooks without timeouts can be cancelled.
            prestart_task = asyncio.create_task(self._run_prestart())
            job_take_task = asyncio.create_task(self.get_jobs(session))
            run_jobs_task = asyncio.create_task(self.run_jobs(session))
            stop_signals_task = asyncio.create_task(self.monitor_stop_signals(session))
            request_loop_tasks = (job_take_task, run_jobs_task, stop_signals_task)
            request_loops_future = asyncio.gather(*request_loop_tasks)

            try:
                done, _ = await asyncio.wait(
                    {prestart_task, request_loops_future},
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if prestart_task in done:
                    try:
                        await prestart_task
                    except BaseException:
                        # Prestart raised instead of returning an error payload.
                        self.kill_worker()
                        raise

                    if self._prestart_error is not None:
                        # If prestart fails, attempt to gracefully cancel everything and shut down.
                        if not stop_signals_task.done():
                            stop_signals_task.cancel()
                        # Keep job intake alive when it is sending a failure result.
                        if (
                            not self._failing_acquired_request
                            and not job_take_task.done()
                        ):
                            job_take_task.cancel()
                        try:
                            await asyncio.wait_for(
                                self._report_prestart_failure(
                                    session,
                                    job_take_task,
                                    stop_signals_task,
                                    run_jobs_task,
                                ),
                                timeout=self.prestart_failure_report_timeout,
                            )
                        except TimeoutError:
                            log.warn("Timed out delivering prestart failure; exiting.")
                    else:
                        await request_loops_future
                else:
                    await request_loops_future
            finally:
                # Drain tasks before closing their shared HTTP session.
                for task in request_loop_tasks:
                    if not task.done():
                        task.cancel()
                if not prestart_task.done():
                    prestart_task.cancel()
                await asyncio.gather(
                    *request_loop_tasks, prestart_task, return_exceptions=True
                )
                await asyncio.gather(request_loops_future, return_exceptions=True)

        # Report startup failures before forcing respawn.
        if self._prestart_error is not None:
            from .rp_fitness import _terminate_unhealthy

            _terminate_unhealthy(1)

    def is_alive(self):
        """
        Return whether the worker is alive or not.
        """
        return not self._shutdown_event.is_set()

    def kill_worker(self):
        """
        Whether to kill the worker.
        """
        log.debug("Kill worker.")
        self._shutdown_event.set()

    def current_occupancy(self) -> int:
        current_queue_count = self.jobs_queue.qsize()
        current_progress_count = self.job_progress.get_job_count()

        log.debug(
            f"JobScaler.status | concurrency: {self.current_concurrency}; queue: {current_queue_count}; progress: {current_progress_count}"
        )
        return current_progress_count + current_queue_count

    async def _claim_one_job_to_fail(self, session: ClientSession) -> None:
        """Prestart failed before this worker held a request. Claim one queued
        request and fail it with the reason.

        Without this, an instant failure never reaches a caller. The worker exits,
        the platform respawns it into the same failure, and the request that
        triggered the scale-up waits out its queue TTL with no explanation.
        """
        payload = self._prestart_error
        if payload is None:
            return
        try:
            jobs = await asyncio.wait_for(
                self.jobs_fetcher(session, 1), timeout=self.prestart_claim_timeout
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - reporting must not mask the failure
            log.debug(f"JobScaler.get_jobs | No request claimed to fail: {error}")
            return

        for job in jobs or []:
            await self._fail_job(session, job, payload)

    async def _report_prestart_failure(
        self,
        session: ClientSession,
        job_take_task: asyncio.Task,
        stop_signals_task: asyncio.Task,
        run_jobs_task: asyncio.Task,
    ) -> None:
        """Wait for claimed requests to receive the startup error, then claim
        one more if this worker never held one."""
        await asyncio.gather(job_take_task, stop_signals_task, return_exceptions=True)
        await run_jobs_task
        # Claim one so the startup failure is surfaced to the user.
        if not self._took_a_request:
            await self._claim_one_job_to_fail(session)

    async def get_jobs(self, session: ClientSession):
        """
        Retrieve multiple jobs from the server in batches using blocking requests.

        Runs the block in an infinite loop while the worker is alive.

        Adds jobs to the JobsQueue
        """
        while self.is_alive():
            if self._prestart_error is not None:
                # Prestart failure is terminal for this worker. Draining requests
                # already held by the worker is owned by run_jobs.
                break
            await self.set_scale()

            if self.take_ahead and self._queue_is_deep and not self.jobs_queue.empty():
                log.debug("JobScaler.get_jobs | Holding jobs. Waiting for a slot.")
                await self._wait_until_queue_drained()
                continue

            jobs_needed = self.current_concurrency - self.current_occupancy()
            if self.take_ahead and self._queue_is_deep and self.current_concurrency > 0:
                jobs_needed += self.take_ahead
            if jobs_needed <= 0:
                log.debug("JobScaler.get_jobs | Queue is full. Waiting to drain.")
                await self._wait_until_drained()
                continue

            try:
                log.debug("JobScaler.get_jobs | Starting job acquisition.")

                # Keep the connection to the blocking call with timeout
                acquired_jobs = await asyncio.wait_for(
                    self.jobs_fetcher(session, jobs_needed),
                    timeout=self.jobs_fetcher_timeout,
                )

                self._queue_is_deep = len(acquired_jobs or []) >= jobs_needed

                if not acquired_jobs:
                    log.debug("JobScaler.get_jobs | No jobs acquired.")
                    continue

                self._took_a_request = True

                if self._prestart_error is not None:
                    self._failing_acquired_request = True
                    try:
                        for job in acquired_jobs:
                            await self._fail_job(session, job, self._prestart_error)
                    finally:
                        self._failing_acquired_request = False
                    return

                for job in acquired_jobs:
                    await self.jobs_queue.put(job)
                    if self.take_ahead:
                        self._queued_job_ids.add(job["id"])
                    self.job_progress.add(job)
                    log.debug("Job Queued", job["id"])
                self._jobs_available.set()

                log.info(f"Jobs in queue: {self.jobs_queue.qsize()}")

            except TooManyRequests:
                log.debug(
                    "JobScaler.get_jobs | Too many requests. Debounce for 5 seconds."
                )
                await asyncio.sleep(5)  # debounce for 5 seconds
            except asyncio.CancelledError:
                log.debug("JobScaler.get_jobs | Request was cancelled.")
                raise  # CancelledError is a BaseException
            except TimeoutError:
                log.debug("JobScaler.get_jobs | Job acquisition timed out. Retrying.")
            except TypeError as error:
                log.debug(f"JobScaler.get_jobs | Unexpected error: {error}.")
            except Exception as error:
                log.error(
                    f"Failed to get job. | Error Type: {type(error).__name__} | Error Message: {str(error)}"
                )
            finally:
                # Yield control back to the event loop
                await asyncio.sleep(0)

    async def _wait_until_queue_drained(self) -> None:
        """Wait for held jobs to leave the buffer or for worker shutdown."""
        while self.is_alive() and not self.jobs_queue.empty():
            self._job_dequeued.clear()
            if self.jobs_queue.empty():
                return
            dequeued = asyncio.create_task(self._job_dequeued.wait())
            stopping = asyncio.create_task(self._shutdown_event.wait())
            try:
                await asyncio.wait(
                    {dequeued, stopping}, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                dequeued.cancel()
                stopping.cancel()

    async def _wait_until_drained(self) -> None:
        """Block until no job is in progress, shutdown begins, or FULL_WAIT_SECONDS pass."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + FULL_WAIT_SECONDS
        while self.is_alive():
            # Clear, then re-check: a slot freed after this point re-arms the event.
            self._slot_freed.clear()
            remaining = deadline - loop.time()
            # Zero concurrency has no slots to free, so wait out the bound
            # rather than return without yielding to the event loop.
            drained = self.current_occupancy() == 0 and self.current_concurrency > 0
            if drained or remaining <= 0:
                return
            freed = asyncio.create_task(self._slot_freed.wait())
            stopping = asyncio.create_task(self._shutdown_event.wait())
            try:
                await asyncio.wait(
                    {freed, stopping},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                freed.cancel()
                stopping.cancel()

    async def run_jobs(self, session: ClientSession):
        """
        Retrieve jobs from the jobs queue and process them concurrently.

        Runs the block in an infinite loop while the worker is alive or jobs queue is not empty.
        """
        tasks: set[asyncio.Task[Any]] = set()

        last_task_count = 0
        while self.is_alive() or not self.jobs_queue.empty():
            # Clear before draining: a job queued after this point re-arms it.
            self._jobs_available.clear()

            # Fetch as many jobs as the concurrency allows; a task that is only
            # sending its result no longer counts against it. Stop once too many
            # uploads are already in flight so a slow result endpoint cannot
            # accumulate unbounded tasks, connections, and retained results.
            while (
                len(tasks) - len(self._sending_results) < self.current_concurrency
                and len(self._sending_results) < MAX_PENDING_RESULT_UPLOADS
                and not self.jobs_queue.empty()
            ):
                job = await self.jobs_queue.get()
                self._queued_job_ids.discard(job["id"])
                self._job_dequeued.set()
                # Create a new task for each job and track it by job id
                task = asyncio.create_task(self.handle_job(session, job))
                tasks.add(task)
                self.jobs_tasks[job["id"]] = task

            if tasks:
                current_task_count = len(tasks)
                if current_task_count != last_task_count:
                    log.info(f"Jobs in progress: {current_task_count}")
                    last_task_count = current_task_count

            finished = await self._wait_for_dispatch_event(tasks)
            tasks.difference_update(finished)

        # Ensure all remaining tasks finish before stopping. Stopped jobs raise
        # CancelledError during this drain, which is expected, but a genuine
        # handler error must not be silently discarded.
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception) and not isinstance(
                result, asyncio.CancelledError
            ):
                log.error(
                    f"JobScaler.run_jobs | Task failed during shutdown drain: {result}"
                )

    async def _wait_for_dispatch_event(
        self, tasks: set[asyncio.Task[Any]]
    ) -> set[asyncio.Task[Any]]:
        """Block until a job finishes, a job is queued, or shutdown begins.

        Waiting on events instead of polling starts a fetched job as soon as
        it is queued; a poll interval delayed every cold start's first job.

        Returns the job tasks that finished.
        """
        # Snapshot once: a signal handler can stop the worker at any bytecode.
        alive = self.is_alive()
        if not alive and not tasks:
            # Intake has stopped, so nothing would ever set _jobs_available.
            return set()

        waiters = {asyncio.create_task(self._jobs_available.wait())}
        if alive:
            # Once shutting down, the set event would wake this loop instantly.
            waiters.add(asyncio.create_task(self._shutdown_event.wait()))
        try:
            done, _ = await asyncio.wait(
                tasks | waiters, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for waiter in waiters:
                waiter.cancel()
        return done & tasks

    async def monitor_stop_signals(self, session: ClientSession):
        """
        Long-polls the dedicated stop channel and stops signalled jobs.

        Runs in an infinite loop while the worker is alive. The Runpod server
        signals a request to be stopped (for example when it is cancelled or
        times out) and this loop stops just that in-progress job, leaving the
        worker's other jobs running.
        """
        if self.stop_signals_fetcher is get_stop_signals and _job_stop_url() is None:
            log.warn(
                "JobScaler.monitor_stop_signals | Stop channel could not be derived "
                "from the job-take URL; per-job stop is disabled for this worker."
            )
            return

        while self.is_alive():
            try:
                # Bound the long-poll so shutdown is not blocked by the shared
                # session's much longer default timeout.
                job_ids = await asyncio.wait_for(
                    self.stop_signals_fetcher(session),
                    timeout=self.stop_signals_fetcher_timeout,
                )
                for job_id in job_ids:
                    await self.stop_job(job_id)

                if not job_ids:
                    # floor delay so the loop can't busy-spin when the server
                    # returns immediately instead of holding the poll open
                    await asyncio.sleep(1)
            except TooManyRequests:
                await asyncio.sleep(5)  # debounce
            except asyncio.CancelledError:
                log.debug("JobScaler.monitor_stop_signals | Request was cancelled.")
                raise  # CancelledError is a BaseException
            except TimeoutError:
                log.debug(
                    "JobScaler.monitor_stop_signals | Stop poll timed out. Retrying."
                )
            except Exception as error:
                log.error(
                    f"JobScaler.monitor_stop_signals | Error Type: {type(error).__name__} | Error Message: {str(error)}"
                )
                await asyncio.sleep(1)  # don't spin on persistent errors
            finally:
                await asyncio.sleep(0)

    async def stop_job(self, job_id: str) -> bool:
        """
        Stop a running job or mark a held job to be skipped before it starts.

        Args:
            job_id: The id of the job to stop.

        Returns:
            True if a matching job was found and stopped, False otherwise.
        """
        task = self.jobs_tasks.get(job_id)
        if task is None:
            if self.take_ahead and job_id in self._queued_job_ids:
                log.info("Stopping queued job.", job_id)
                self._stopped_jobs.add(job_id)
                return True
            log.debug(f"JobScaler.stop_job | No in-progress job for {job_id}.")
            return False
        if job_id in self._sending_stop_pod:
            # A repeated stop must not interrupt the stopPod send. Before that
            # point it may: it is how a handler stuck in cancel cleanup exits.
            log.debug(f"JobScaler.stop_job | {job_id} is already sending stopPod.")
            return False

        log.info("Stopping job.", job_id)
        self._stopped_jobs.add(job_id)
        if inspect.getcoroutinestate(task.get_coro()) == inspect.CORO_CREATED:
            # Cancelling a task before its first step skips handle_job's
            # try/finally entirely; handle_job checks _stopped_jobs on entry.
            return True
        task.cancel()
        return True

    async def handle_job(self, session: ClientSession, job: dict[str, Any]):
        """
        Process an individual job. This function is run concurrently for multiple jobs.
        """
        batch_id_token = _set_batch_id(job.get("batchId"))
        try:
            log.debug("Handling Job", job["id"])
            if job["id"] in self._stopped_jobs:
                # Stopped before this task first ran (see stop_job).
                raise asyncio.CancelledError

            # A handler runs only after prestart succeeds.
            if self.prestart_hooks:
                await self._wait_for_prestart()
                if self._prestart_error is not None:
                    await self._fail_job(session, job, self._prestart_error)
                    return
                if not self._prestart_succeeded:
                    await self._fail_job(
                        session, job, build_prestart_cancelled_payload()
                    )
                    return

            if self.jobs_handler is handle_job:
                job_result = await self.jobs_handler(
                    session,
                    self.config,
                    job,
                    on_result_ready=lambda result: self._release_slot(job, result),
                )
            else:
                job_result = await self.jobs_handler(session, self.config, job)
            self._stop_intake_if_refreshing(job, job_result)

        except asyncio.CancelledError:
            log.info("Job stopped.", job["id"])
            if job["id"] in self._stopped_jobs:
                await self._refresh_after_stop(session, job)
            raise  # CancelledError is a BaseException

        except Exception as err:
            log.error(f"Error handling job: {err}", job["id"])
            raise

        finally:
            # Inform Queue of a task completion
            self.jobs_queue.task_done()

            # Job is no longer in progress
            if job["id"] in self._sending_results:
                self._sending_results.discard(job["id"])
            else:
                self.job_progress.remove(job)
            self.jobs_tasks.pop(job["id"], None)
            self._stopped_jobs.discard(job["id"])
            self._sending_stop_pod.discard(job["id"])
            self._slot_freed.set()

            log.debug("Finished Job", job["id"])
            _reset_batch_id(batch_id_token)

    def _requests_refresh(self, job_result: Any) -> bool:
        """Whether this job asks the worker to refresh (restart) after it."""
        return bool(
            self.config.get("refresh_worker", False)
            or (isinstance(job_result, dict) and job_result.get("stopPod"))
        )

    def _stop_intake_if_refreshing(self, job: dict[str, Any], job_result: Any) -> None:
        """Stop intake before this job's slot is freed: the platform restarts
        the worker on stopPod, killing any job taken meanwhile."""
        if not self.is_alive():
            return
        if self._requests_refresh(job_result):
            log.info("Refresh requested, taking no more jobs.", job["id"])
            self.kill_worker()

    async def _refresh_after_stop(
        self, session: ClientSession, job: dict[str, Any]
    ) -> None:
        """Honor the start-time refresh_worker flag for a stopped job.

        A stopped job never returns, so the normal refresh (stopPod on the
        job's result) would be skipped and the worker would take the next job
        with whatever the stopped handler left behind: running subprocesses,
        files, module state. Stop intake and send stopPod instead. The platform
        has already ended the request, so it keeps the request's status and
        only acts on stopPod.
        """
        if not self.config.get("refresh_worker", False):
            return
        log.info("refresh_worker flag set, stopping pod after stopped job.", job["id"])
        self.kill_worker()
        self._sending_stop_pod.add(job["id"])
        await self._drain_earlier_uploads(job["id"])
        result = {"error": STOPPED_JOB_ERROR, "stopPod": True}
        await send_result(session, result, job, is_stream=False)

    async def _release_slot(self, job: dict[str, Any], job_result: Any) -> None:
        """Free a finished job's slot before its result is sent.

        The result upload takes a full round trip (~0.3 s measured on
        serverless), and a single-slot worker used to wait it out before
        asking for the next job. Taking the next job while the upload is in
        flight hides it for every job queued behind another.
        """
        refreshing = self._requests_refresh(job_result)
        self._stop_intake_if_refreshing(job, job_result)
        self._sending_results.add(job["id"])
        self.job_progress.remove(job)
        self._slot_freed.set()
        if refreshing:
            # Let earlier uploads land before this refresh result reaches the
            # platform: once it sees stopPod it can restart the worker and kill
            # a result still in flight.
            await self._drain_earlier_uploads(job["id"])

    async def _drain_earlier_uploads(self, job_id: str) -> None:
        """Wait for every in-flight result upload other than this job's.

        Stopped jobs are skipped: their upload was cancelled, and a stopped
        job waits here too, so two of them would wait on each other forever.
        asyncio.wait, unlike gather, leaves the uploads running if this
        waiter is cancelled.
        """
        pending = [
            task
            for other_id in list(self._sending_results)
            if other_id != job_id
            and other_id not in self._stopped_jobs
            and (task := self.jobs_tasks.get(other_id)) is not None
        ]
        if pending:
            await asyncio.wait(pending)

    async def _wait_for_prestart(self) -> None:
        """Wait for prestart to finish or shutdown to begin."""
        ready = asyncio.create_task(self._prestart_ready.wait())
        stopping = asyncio.create_task(self._shutdown_event.wait())
        try:
            await asyncio.wait({ready, stopping}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ready.cancel()
            stopping.cancel()

    async def _fail_job(
        self, session: ClientSession, job: dict[str, Any], payload: dict[str, Any]
    ):
        """Fail a request because prestart did not complete."""
        log.error(f"Failing job before prestart completed. | {job['id']}")
        await send_result(session, {"error": json.dumps(payload)}, job, is_stream=False)

    async def _run_prestart(self):
        """Run hooks beside queue intake, then release held handlers."""
        try:
            self._prestart_error = await run_prestart_phase(
                self.prestart_hooks, self.config.get("prestart_timeout")
            )
            if self._prestart_error is None:
                self._prestart_succeeded = True
            else:
                self.kill_worker()
        finally:
            # Wake held handlers; the success flag distinguishes cancellation.
            self._prestart_ready.set()
