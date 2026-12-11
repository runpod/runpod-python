"""One aiohttp ClientSession per running event loop.

An aiohttp session owns a connection pool bound to the loop that created it,
so it cannot be a plain module global. Creating one per request (the old
behaviour) pays a TCP and TLS handshake every time; sharing one per loop keeps
connections alive across calls, retries and polls.

Lifetime rules:

* The session is created lazily, on first use inside a running loop.
* It is closed when that loop shuts down: a sentinel async generator is
  started on the loop, and ``asyncio.run`` / ``asyncio.Runner`` finalize
  async generators (``loop.shutdown_asyncgens``) before closing the loop, which
  closes the session while the loop can still run its cleanup.
* Loops that run until process exit (a background loop thread) are covered by
  an ``atexit`` hook that closes their session on that loop.
* A loop closed with plain ``loop.close()`` skips that finalization. Its
  entry is dropped the next time any loop asks for a session, because the
  session references its loop and would otherwise keep it alive, or at exit
  when no later call comes. The session
  is marked closed first, since it can no longer be awaited closed on that
  loop, so aiohttp does not report it as leaked; its sockets are released
  when they are garbage collected.
* After ``fork`` the child must not touch pooled sockets shared with the
  parent, so it forgets every session without closing it, and a sentinel
  finalized in the child does not close the session either.

The session has no connection cap, matching ``runpod.http_client``, and keeps
no cookies: callers with different API keys share it, so a cookie set for one
caller must never be sent for another. It resolves names with the system
resolver: aiohttp's aiodns resolver is cached per loop and only released when
the session closes, so a loop closed without finalization would stay alive.
Pooled connections make lookups rare, so the faster resolver buys little here.

Callers must not close the returned session and must pass timeouts per
request, because the session is shared by unrelated callers.
"""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextlib
import inspect
import os
import threading
import time
import weakref
from collections.abc import AsyncIterator, Coroutine
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import aiohttp

ATEXIT_CLOSE_TIMEOUT_SECONDS = 5.0
# how often the exit hook checks for loops that closed under a queued close
ATEXIT_CLOSE_POLL_SECONDS = 0.05


class _LoopSession:
    """session plus the sentinel generator that closes it with its loop."""

    def __init__(self, session: aiohttp.ClientSession, sentinel: AsyncIterator[None]):
        self.session = session
        self.sentinel = sentinel


_lock = threading.Lock()
_sessions: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopSession] = (
    weakref.WeakKeyDictionary()
)
# Parent-owned sessions inherited through fork. Kept referenced so garbage
# collection in the child never closes sockets the parent still uses.
_inherited: list[_LoopSession] = []


async def _close_on_loop_shutdown(
    loop: asyncio.AbstractEventLoop, session: aiohttp.ClientSession
) -> AsyncIterator[None]:
    owner_pid = os.getpid()
    try:
        yield
    finally:
        # a forked child that finalizes the inherited loop must leave the
        # parent's pooled sockets alone
        if os.getpid() == owner_pid:
            await session.close()
            _forget(loop, session)


def _forget(loop: asyncio.AbstractEventLoop, session: aiohttp.ClientSession) -> None:
    """drop the loop's entry so neither the loop nor its session is retained."""
    with _lock:
        entry = _sessions.get(loop)
        if entry is not None and entry.session is session:
            del _sessions[loop]


def _drop_closed_loops() -> None:
    """forget sessions of loops closed without finalizing async generators."""
    for loop in [loop for loop in _sessions if loop.is_closed()]:
        _mark_closed(_sessions.pop(loop).session)


def _mark_closed(session: aiohttp.ClientSession) -> None:
    """close a session whose loop is gone, without running anything on that loop.

    The public ``close()`` is a coroutine that needs the loop. The connector's
    synchronous ``_close()`` skips loop work once the loop is closed and only
    clears the pool and flags the connector closed, which is what stops
    aiohttp from logging an unclosed session and connector.
    """
    connector = session.connector
    if connector is None or connector.closed:
        return
    try:
        connector._close()  # pylint: disable=protected-access
    except (AttributeError, RuntimeError):
        # a future aiohttp without this helper, or work it could not cancel
        # on the dead loop: fall back to aiohttp's own unclosed warning
        pass


def _new_session() -> aiohttp.ClientSession:
    # imported here so importing this module stays cheap for callers
    # that never make a request
    import aiohttp  # pylint: disable=import-outside-toplevel

    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=0, resolver=aiohttp.ThreadedResolver()),
        cookie_jar=aiohttp.DummyCookieJar(),
    )


async def get_session() -> aiohttp.ClientSession:
    """return the shared session for the running loop, creating it on first use."""
    loop = asyncio.get_running_loop()
    with _lock:
        _drop_closed_loops()
        entry = _sessions.get(loop)
        if entry is not None and not entry.session.closed:
            return entry.session
        session = _new_session()
        sentinel = _close_on_loop_shutdown(loop, session)
        _sessions[loop] = _LoopSession(session, sentinel)
    # Advance to the first yield so the loop tracks the generator and
    # finalizes it at shutdown.
    await sentinel.__anext__()
    return session


class _PendingClose:
    """a session close queued on another thread's loop.

    The loop can close after the close is queued but before it starts, so the
    coroutine is kept here to be closed by hand when that happens.
    """

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        session: aiohttp.ClientSession,
        coroutine: Coroutine[Any, Any, None],
        future: concurrent.futures.Future[None],
    ):
        self.loop = loop
        self.session = session
        self.coroutine = coroutine
        self.future = future

    def abandoned(self) -> bool:
        """true once the loop has closed without ever starting the close."""
        return (
            self.loop.is_closed()
            and inspect.getcoroutinestate(self.coroutine) == inspect.CORO_CREATED
        )

    def abandon(self) -> None:
        self._finalize_task()
        self.coroutine.close()
        _mark_closed(self.session)

    def _finalize_task(self) -> None:
        """silence the pending task the loop may have created for the close.

        If the loop ran the scheduling callback but stopped before the task
        first stepped, the task stays pending forever and asyncio logs
        "Task was destroyed but it is pending" when it is collected. The task
        cannot finish without its loop, so it is told not to log, as
        ``BaseEventLoop.run_until_complete`` does for its own unfinished task.
        """
        for task in asyncio.all_tasks(self.loop):
            if task.get_coro() is self.coroutine:
                task._log_destroy_pending = False  # type: ignore[attr-defined]  # pylint: disable=protected-access


def _submit_close(
    loop: asyncio.AbstractEventLoop, session: aiohttp.ClientSession
) -> _PendingClose | None:
    """queue session.close() on its loop, or mark it closed if the loop is gone.

    The loop can close between the caller's ``is_running`` check and this
    call, so queueing may fail; that must not abort cleanup of other loops.
    """
    close = session.close()
    try:
        future = asyncio.run_coroutine_threadsafe(close, loop)
    except RuntimeError:
        close.close()
        _mark_closed(session)
        return None
    return _PendingClose(loop, session, close, future)


def _await_closes(closes: list[_PendingClose], timeout: float) -> None:
    """wait for queued closes, cleaning up any whose loop closes before they start.

    The wait runs in short slices so a loop that closes mid-wait is noticed
    and its close abandoned instead of holding exit for the whole timeout.
    """
    deadline = time.monotonic() + timeout
    while closes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        concurrent.futures.wait(
            [close.future for close in closes],
            timeout=min(remaining, ATEXIT_CLOSE_POLL_SECONDS),
            return_when=concurrent.futures.FIRST_COMPLETED,
        )
        still_pending = []
        for close in closes:
            if close.future.done():
                continue
            if close.abandoned():
                close.abandon()
                continue
            still_pending.append(close)
        closes = still_pending
    for close in closes:
        # cancelling wakes the loop, which raises if it closed meanwhile
        with contextlib.suppress(RuntimeError):
            close.future.cancel()


def _close_remaining_sessions() -> None:
    """atexit: close sessions whose loop is still running in another thread.

    Sessions of loops already closed by hand are marked closed here too, since
    no later get_session call will drop them. Every close is queued before
    any is awaited, so blocked loops share one timeout instead of adding up.
    """
    with _lock:
        _drop_closed_loops()
        entries = list(_sessions.items())
    closes = []
    for loop, entry in entries:
        if not loop.is_running() or entry.session.closed:
            continue
        close = _submit_close(loop, entry.session)
        if close is not None:
            closes.append(close)
    _await_closes(closes, ATEXIT_CLOSE_TIMEOUT_SECONDS)


def _forget_sessions_in_child() -> None:
    global _lock  # pylint: disable=global-statement
    _lock = threading.Lock()
    _inherited.extend(_sessions.values())
    _sessions.clear()


atexit.register(_close_remaining_sessions)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_sessions_in_child)
