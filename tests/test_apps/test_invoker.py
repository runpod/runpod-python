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


class SyncProbe:
    """sync generator counterpart of Probe for worker-local generator functions."""

    def __init__(self):
        self.finalized = False
        self.generators = []

    def stream(self, count=5):
        gen = self._stream(count)
        self.generators.append(gen)
        return gen

    def _stream(self, count):
        try:
            yield from range(count)
        finally:
            self.finalized = True


class ProbeTarget:
    """target whose stream_job hands out generators retained by a Probe."""

    def __init__(self):
        self.probe = Probe()

    async def submit(self, payload):
        return {"id": "job-1", "status": "IN_QUEUE"}

    def build_payload(self, fn, spec, args, kwargs):
        return {"input": {}}

    def stream_job(self, job_id, *, timeout=300.0):
        return self.probe.stream()


def _close_after_first(iterator):
    assert next(iterator) == 0
    iterator.close()


def _local_env(monkeypatch):
    for var in ("RUNPOD_ENDPOINT_ID", "RUNPOD_POD_ID", "RUNPOD_DEV_SESSION"):
        monkeypatch.delenv(var, raising=False)


def test_job_stream_early_close_closes_retained_target_stream():
    from runpod.apps.job import Job

    target = ProbeTarget()
    _close_after_first(Job({"id": "job-1"}, target).stream())
    assert target.probe.finalized


def test_queue_stub_stream_early_close_closes_retained_target_stream(monkeypatch):
    import runpod

    target = ProbeTarget()
    stub = runpod.Queue(app="other-app", name="q")
    monkeypatch.setattr(stub, "_target", lambda: target)
    _close_after_first(stub.stream(prompt="hi"))
    assert target.probe.finalized


def test_handle_remote_stream_early_close_closes_retained_target_stream(
    monkeypatch,
):
    from runpod.apps import App
    from runpod.apps.app import _clear_registry

    _local_env(monkeypatch)
    _clear_registry()
    try:
        app = App("my-app")

        @app.queue(name="gen")
        def gen(n):
            yield from range(n)

        target = ProbeTarget()

        async def resolve(spec):
            return target

        monkeypatch.setattr(app, "_resolve", resolve)
        _close_after_first(gen.stream(2))
        assert target.probe.finalized
    finally:
        _clear_registry()


@pytest.mark.parametrize("probe_cls", [Probe, SyncProbe])
def test_handle_worker_stream_early_close_closes_retained_generator(
    monkeypatch, probe_cls
):
    from runpod.apps import App, Context
    from runpod.apps import handles
    from runpod.apps.app import _clear_registry

    _clear_registry()
    try:
        app = App("my-app")
        probe = probe_cls()
        handle = app.queue(name="gen")(probe.stream)
        monkeypatch.setattr(handles, "current_context", lambda: Context.WORKER)
        monkeypatch.setattr(type(handle), "_is_current_worker", lambda self: True)
        monkeypatch.setattr(type(handle), "_guard_generator", lambda self: None)
        _close_after_first(handle.stream())
        assert probe.finalized
    finally:
        _clear_registry()


async def test_live_target_stream_early_close_closes_retained_client_stream():
    from runpod.apps.targets import LiveTarget

    target = LiveTarget("ep123", "chat")
    probe = Probe()
    target._client = type(
        "Client", (), {"stream": lambda self, job_id, timeout: probe.stream()}
    )()
    target._unwrap_response = lambda chunk: chunk
    stream = target.stream_job("j1", timeout=10)
    assert await stream.__anext__() == 0
    await stream.aclose()
    assert probe.finalized
