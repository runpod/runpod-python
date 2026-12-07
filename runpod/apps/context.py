"""execution context detection and the sync/async bridge."""

import asyncio
import concurrent.futures
import logging
import os
import threading
import time
from collections.abc import Callable, Coroutine
from enum import Enum
from typing import Any

log = logging.getLogger(__name__)
CLEANUP_TIMEOUT = 30.0
BRIDGE_CLEANUP_TIMEOUT = CLEANUP_TIMEOUT + 5.0


class Context(Enum):
    """where the current process is running."""

    LOCAL = "local"
    """dev machine, plain `python main.py`."""

    DEV = "dev"
    """inside an `rp flash dev` session (ephemeral live provisioning)."""

    WORKER = "worker"
    """inside a runpod serverless endpoint or pod."""


def current_context() -> Context:
    """detect the execution context from the environment."""
    if os.getenv("RUNPOD_ENDPOINT_ID") or os.getenv("RUNPOD_POD_ID"):
        return Context.WORKER
    if os.getenv("RUNPOD_DEV_SESSION"):
        return Context.DEV
    return Context.LOCAL


def deployed_identity() -> tuple[str, str, str] | None:
    """app, environment and resource identity for a deployed worker."""
    if not (
        os.getenv("RUNPOD_RUNTIME_KIND") == "task"
        or os.getenv("RUNPOD_BUILD_ID")
        or os.getenv("FLASH_APP_NAME")
        or os.getenv("FLASH_RESOURCE_NAME")
    ):
        return None
    app = os.getenv("FLASH_APP_NAME")
    environment = os.getenv("FLASH_ENVIRONMENT")
    resource = os.getenv("FLASH_RESOURCE_NAME")
    fields = (app, environment, resource)
    build = os.getenv("RUNPOD_BUILD_ID")
    if any(not value or value != value.strip() for value in (*fields, build)):
        raise RuntimeError(
            "deployed flash requires app, environment, resource and build identity"
        )
    assert app is not None and environment is not None and resource is not None
    return app, environment, resource


def is_local() -> bool:
    """true when not running inside a runpod container.

    usable as a module-level guard so code only runs on the dev machine:

        if runpod.is_local():
            print("running or imported locally")
    """
    return current_context() is not Context.WORKER


class _LoopThread:
    """a dedicated background event loop for driving async engine code
    from synchronous callers.

    this makes `.remote()` safe to call both from plain sync code and from
    inside an already-running event loop (where `asyncio.run` would raise).
    """

    _loop: "asyncio.AbstractEventLoop | None" = None
    _lock = threading.Lock()

    @classmethod
    def _ensure_loop(cls) -> asyncio.AbstractEventLoop:
        with cls._lock:
            if cls._loop is None or cls._loop.is_closed():
                loop = asyncio.new_event_loop()
                thread = threading.Thread(
                    target=loop.run_forever,
                    name="runpod-apps-loop",
                    daemon=True,
                )
                thread.start()
                cls._loop = loop
        return cls._loop

    @classmethod
    def run(cls, coro: Coroutine[Any, Any, Any]) -> Any:
        loop = cls._ensure_loop()
        completed = threading.Event()
        interrupted = threading.Event()
        running = []

        async def run():
            running.append(asyncio.current_task())
            try:
                if interrupted.is_set():
                    coro.close()
                    raise asyncio.CancelledError()
                return await coro
            finally:
                completed.set()

        bridged = run()

        def release_unscheduled():
            # queued after cancel(), so a scheduled task has usually started
            # by now (FIFO call_soon order). the interrupted check in run()
            # is what closes the race if it has not.
            if running:
                return
            bridged.close()
            coro.close()
            completed.set()

        def cancel():
            # idempotent: a signal can interrupt the request after it queued
            if interrupted.is_set():
                return
            interrupted.set()
            if running:
                running[0].cancel()
                return
            loop.call_soon(release_unscheduled)

        # schedule inside the try: a signal can land while scheduling is
        # still returning, after the loop thread has started the operation
        try:
            future = asyncio.run_coroutine_threadsafe(bridged, loop)
            while True:
                try:
                    return future.result(timeout=0.2)
                except concurrent.futures.TimeoutError:
                    if future.done():
                        raise
        except BaseException:
            cls._await_cleanup(loop, cancel, completed)
            raise

    @staticmethod
    def _await_cleanup(
        loop: asyncio.AbstractEventLoop,
        cancel: Callable[[], None],
        completed: threading.Event,
    ) -> None:
        """request cancellation, then wait for the operation's cleanup.

        every step runs inside the try, so further signals are absorbed and
        the caller re-raises the first one. a signal can interrupt the cancel
        request after it was queued; the request is repeated, so cancel must
        be idempotent.
        """
        deadline = None
        requested = False
        while True:
            try:
                if completed.is_set():
                    return
                if deadline is None:
                    deadline = time.monotonic() + BRIDGE_CLEANUP_TIMEOUT
                if not requested:
                    try:
                        loop.call_soon_threadsafe(cancel)
                    except RuntimeError:
                        # loop is closed: retrying would busy-spin, so
                        # fall through to the bounded wait instead
                        log.debug("cancel request rejected by closed loop")
                    requested = True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    log.warning("interrupted operation cleanup is still pending")
                    return
                completed.wait(min(remaining, 0.2))
            except BaseException:
                continue


def block(coro: Coroutine[Any, Any, Any]) -> Any:
    """run a coroutine to completion from a synchronous caller."""
    return _LoopThread.run(coro)
