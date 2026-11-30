"""tests for sync/async invocation wrappers."""

import subprocess
import sys

import pytest

from runpod.apps.invoker import StreamInvoker


class Probe:
    """async generator factory that records its lifecycle.

    the probe keeps a strong reference to every generator it creates so the
    interpreter's garbage-collection finalizer cannot close it for us: only
    an explicit aclose() from StreamInvoker can run the finally block.
    """

    def __init__(self):
        self.finalized = False
        self.generators = []

    def stream(self, count=5):
        agen = self._stream(count)
        self.generators.append(agen)
        return agen

    async def _stream(self, count):
        try:
            for index in range(count):
                yield index
        finally:
            self.finalized = True


def test_full_iteration_yields_all_items_and_finalizes():
    probe = Probe()
    assert list(StreamInvoker(probe.stream)(3)) == [0, 1, 2]
    assert probe.finalized


def test_closing_sync_iterator_early_closes_async_generator():
    probe = Probe()
    iterator = StreamInvoker(probe.stream)()
    assert next(iterator) == 0
    assert not probe.finalized

    iterator.close()

    assert probe.finalized


def test_consumer_exception_closes_async_generator():
    probe = Probe()
    iterator = StreamInvoker(probe.stream)()
    with pytest.raises(RuntimeError, match="boom"):
        try:
            for _ in iterator:
                raise RuntimeError("boom")
        finally:
            iterator.close()
    assert probe.finalized


def test_failure_inside_async_generator_propagates():
    class Failing:
        async def stream(self):
            yield 1
            raise ValueError("stream broke")

    iterator = StreamInvoker(Failing().stream)()
    assert next(iterator) == 1
    with pytest.raises(ValueError, match="stream broke"):
        next(iterator)


def test_interrupt_during_pending_advance_preserves_keyboard_interrupt():
    """an interrupted advance whose cleanup outlives the bridge deadline must
    surface the KeyboardInterrupt, not a RuntimeError from a concurrent aclose().
    """
    script = """
import asyncio
import os
import signal
import threading
from runpod.apps import context
from runpod.apps.invoker import StreamInvoker

context.BRIDGE_CLEANUP_TIMEOUT = 0.05
waiting = threading.Event()

async def stream():
    yield 0
    try:
        waiting.set()
        await asyncio.Future()
    finally:
        await asyncio.sleep(1)

def interrupt():
    assert waiting.wait(5)
    os.kill(os.getpid(), signal.SIGINT)

iterator = StreamInvoker(stream)()
assert next(iterator) == 0
threading.Thread(target=interrupt, daemon=True).start()
try:
    next(iterator)
except KeyboardInterrupt:
    pass
else:
    raise AssertionError("interruption was swallowed")
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
