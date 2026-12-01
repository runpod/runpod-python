"""tests for context detection and remote dispatch."""

import asyncio
import inspect
import os
import subprocess
import sys
import threading
import time
from unittest.mock import AsyncMock, patch

import pytest

import runpod
from runpod.apps import App, Context, current_context, is_local
from runpod.apps.app import _clear_registry
from runpod.apps.context import _LoopThread, block
from runpod.apps.errors import (
    EndpointNotFound,
    InvalidResourceError,
    RemoteExecutionError,
)
from runpod.apps.targets import (
    SentinelTarget,
    args_to_input,
    unwrap_job_output,
)


@pytest.fixture(autouse=True)
def clean_registry():
    _clear_registry()
    yield
    _clear_registry()


class TestContextDetection:
    def test_local_by_default(self, monkeypatch):
        for var in ("RUNPOD_ENDPOINT_ID", "RUNPOD_POD_ID", "RUNPOD_DEV_SESSION"):
            monkeypatch.delenv(var, raising=False)
        assert current_context() is Context.LOCAL
        assert is_local() is True

    def test_worker_via_endpoint_id(self, monkeypatch):
        monkeypatch.setenv("RUNPOD_ENDPOINT_ID", "ep-1")
        assert current_context() is Context.WORKER
        assert is_local() is False

    def test_worker_via_pod_id(self, monkeypatch):
        monkeypatch.delenv("RUNPOD_ENDPOINT_ID", raising=False)
        monkeypatch.setenv("RUNPOD_POD_ID", "pod-1")
        assert current_context() is Context.WORKER

    def test_dev_session(self, monkeypatch):
        for var in ("RUNPOD_ENDPOINT_ID", "RUNPOD_POD_ID"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("RUNPOD_DEV_SESSION", "1")
        assert current_context() is Context.DEV
        assert is_local() is True


class TestArgsToInput:
    def test_positional_mapped_to_names(self):
        def fn(prompt, temp):
            pass

        assert args_to_input(fn, ("hi", 0.5), {}) == {"prompt": "hi", "temp": 0.5}

    def test_kwargs_merged(self):
        def fn(a, b):
            pass

        assert args_to_input(fn, (1,), {"b": 2}) == {"a": 1, "b": 2}

    def test_empty_gets_placeholder(self):
        def fn():
            pass

        assert args_to_input(fn, (), {}) == {"__empty": True}

    def test_too_many_positional(self):
        def fn(a):
            pass

        with pytest.raises(TypeError):
            args_to_input(fn, (1, 2), {})


class TestUnwrapJobOutput:
    def test_output_extracted(self):
        assert unwrap_job_output({"status": "COMPLETED", "output": {"x": 1}}) == {
            "x": 1
        }

    def test_failed_raises(self):
        with pytest.raises(RemoteExecutionError):
            unwrap_job_output({"status": "FAILED", "error": "boom"})

    def test_error_in_output_raises(self):
        with pytest.raises(RemoteExecutionError):
            unwrap_job_output({"status": "COMPLETED", "output": {"error": "bad"}})


class TestRemoteDispatch:
    def test_remote_sync_via_sentinel(self, monkeypatch):
        for var in ("RUNPOD_ENDPOINT_ID", "RUNPOD_POD_ID", "RUNPOD_DEV_SESSION"):
            monkeypatch.delenv(var, raising=False)
        app = App("my-app")

        @app.queue(name="q")
        def q(x):
            return x

        with patch.object(
            SentinelTarget, "invoke", new_callable=AsyncMock
        ) as mock_invoke:
            mock_invoke.return_value = {"doubled": 4}
            result = q.remote(2)

        assert result == {"doubled": 4}
        mock_invoke.assert_awaited_once_with({"input": {"x": 2}})

    async def test_remote_aio(self, monkeypatch):
        for var in ("RUNPOD_ENDPOINT_ID", "RUNPOD_POD_ID", "RUNPOD_DEV_SESSION"):
            monkeypatch.delenv(var, raising=False)
        app = App("my-app")

        @app.queue(name="q")
        async def q(x):
            return x

        with patch.object(
            SentinelTarget, "invoke", new_callable=AsyncMock
        ) as mock_invoke:
            mock_invoke.return_value = {"ok": True}
            result = await q.remote.aio(1)

        assert result == {"ok": True}

    def test_remote_with_options_merges_payload(self, monkeypatch):
        for var in ("RUNPOD_ENDPOINT_ID", "RUNPOD_POD_ID", "RUNPOD_DEV_SESSION"):
            monkeypatch.delenv(var, raising=False)
        app = App("my-app")

        @app.queue(name="q")
        def q(x):
            return x

        with patch.object(
            SentinelTarget, "invoke", new_callable=AsyncMock
        ) as mock_invoke:
            mock_invoke.return_value = {"ok": 1}
            q.with_options(
                webhook="https://hook", execution_timeout=5000, low_priority=True
            ).remote(2)

        mock_invoke.assert_awaited_once_with(
            {
                "input": {"x": 2},
                "webhook": "https://hook",
                "policy": {"executionTimeout": 5000, "lowPriority": True},
            }
        )

    def test_spawn_with_options_merges_payload(self, monkeypatch):
        for var in ("RUNPOD_ENDPOINT_ID", "RUNPOD_POD_ID", "RUNPOD_DEV_SESSION"):
            monkeypatch.delenv(var, raising=False)
        app = App("my-app")

        @app.queue(name="q")
        def q(x):
            return x

        with patch.object(
            SentinelTarget, "submit", new_callable=AsyncMock
        ) as mock_submit:
            mock_submit.return_value = {"id": "job-1", "status": "IN_QUEUE"}
            q.with_options(s3_config={"bucketName": "b"}).spawn(1)

        mock_submit.assert_awaited_once_with(
            {"input": {"x": 1}, "s3Config": {"bucketName": "b"}}
        )

    def test_with_options_returns_new_handle(self, monkeypatch):
        for var in ("RUNPOD_ENDPOINT_ID", "RUNPOD_POD_ID", "RUNPOD_DEV_SESSION"):
            monkeypatch.delenv(var, raising=False)
        app = App("my-app")

        @app.queue(name="q")
        def q(x):
            return x

        bound = q.with_options(webhook="https://hook")
        assert bound is not q
        assert q._job_options == {}
        # policy fields deep-merge across chained calls
        chained = q.with_options(execution_timeout=1).with_options(ttl=2)
        assert chained._job_options == {"policy": {"executionTimeout": 1, "ttl": 2}}

    def test_with_options_rejects_tasks(self):
        app = App("my-app")

        @app.task(name="t")
        def t(x):
            return x

        with pytest.raises(InvalidResourceError, match="only to @app.queue"):
            t.with_options(webhook="https://hook")

    def test_worker_executes_own_body(self, monkeypatch):
        monkeypatch.setenv("RUNPOD_ENDPOINT_ID", "ep-1")
        monkeypatch.setenv("FLASH_RESOURCE_NAME", "q")
        monkeypatch.setenv("FLASH_APP_NAME", "my-app")
        monkeypatch.setenv("FLASH_ENVIRONMENT", "production")
        monkeypatch.setenv("RUNPOD_BUILD_ID", "build-1")
        app = App("my-app")

        @app.queue(name="q")
        def q(x):
            return x * 10

        assert q.remote(4) == 40

    def test_worker_local_recursion_from_sync_and_async_callers(self):
        script = """
import asyncio
import runpod

app = runpod.App("self-smoke")

@app.queue(cpu="cpu3c-2-4")
def countdown(n):
    return 0 if n == 0 else 1 + countdown.remote(n - 1)

assert countdown.remote(3) == 3

async def main():
    results = await asyncio.gather(*(countdown.remote.aio(4) for _ in range(40)))
    assert results == [4] * 40

asyncio.run(main())
"""
        subprocess.run(
            [sys.executable, "-c", script],
            env={
                **os.environ,
                "RUNPOD_POD_ID": "local-worker",
                "RUNPOD_DEV_APP": "self-smoke",
                "RUNPOD_DEV_RESOURCE": "countdown",
            },
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_worker_calls_sibling_via_sentinel(self, monkeypatch):
        monkeypatch.setenv("RUNPOD_ENDPOINT_ID", "ep-1")
        monkeypatch.setenv("FLASH_RESOURCE_NAME", "other")
        monkeypatch.setenv("FLASH_APP_NAME", "my-app")
        monkeypatch.setenv("FLASH_ENVIRONMENT", "production")
        monkeypatch.setenv("RUNPOD_BUILD_ID", "build-1")
        app = App("my-app")

        @app.queue(name="q")
        def q(x):
            return x

        with patch.object(
            SentinelTarget, "invoke", new_callable=AsyncMock
        ) as mock_invoke:
            mock_invoke.return_value = "remote-result"
            result = q.remote(1)

        assert result == "remote-result"

    def test_dev_without_provisioned_target_raises(self, monkeypatch):
        for var in ("RUNPOD_ENDPOINT_ID", "RUNPOD_POD_ID"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("RUNPOD_DEV_SESSION", "1")
        app = App("my-app")

        @app.queue(name="q")
        def q():
            pass

        with pytest.raises(EndpointNotFound):
            q.remote()

    def test_spawn_returns_job(self, monkeypatch):
        for var in ("RUNPOD_ENDPOINT_ID", "RUNPOD_POD_ID", "RUNPOD_DEV_SESSION"):
            monkeypatch.delenv(var, raising=False)
        app = App("my-app")

        @app.queue(name="q")
        def q(x):
            return x

        with patch.object(
            SentinelTarget, "submit", new_callable=AsyncMock
        ) as mock_submit:
            mock_submit.return_value = {"id": "job-1", "status": "IN_QUEUE"}
            job = q.spawn(1)

        assert isinstance(job, runpod.Job)
        assert job.id == "job-1"

    def test_stream_generator_function(self, monkeypatch):
        for var in ("RUNPOD_ENDPOINT_ID", "RUNPOD_POD_ID", "RUNPOD_DEV_SESSION"):
            monkeypatch.delenv(var, raising=False)
        app = App("my-app")

        @app.queue(name="gen")
        def gen(n):
            yield from range(n)

        async def fake_stream(self, job_id, *, timeout=300.0):
            for chunk in ("x", "y"):
                yield chunk

        with (
            patch.object(
                SentinelTarget, "submit", new_callable=AsyncMock
            ) as mock_submit,
            patch.object(SentinelTarget, "stream_job", fake_stream),
        ):
            mock_submit.return_value = {"id": "job-1", "status": "IN_QUEUE"}
            chunks = list(gen.stream(2))

        assert chunks == ["x", "y"]

    def test_stream_rejects_non_generator(self, monkeypatch):
        for var in ("RUNPOD_ENDPOINT_ID", "RUNPOD_POD_ID", "RUNPOD_DEV_SESSION"):
            monkeypatch.delenv(var, raising=False)
        app = App("my-app")

        @app.queue(name="plain")
        def plain(x):
            return x

        with pytest.raises(InvalidResourceError, match="not a generator"):
            list(plain.stream(1))


class TestStubs:
    def test_queue_stub_requires_name_or_id(self):
        with pytest.raises(ValueError):
            runpod.Queue(app="a")
        with pytest.raises(ValueError):
            runpod.Queue(app="a", name="x", id="y")

    def test_queue_stub_remote(self):
        stub = runpod.Queue(app="other-app", name="q")
        with patch.object(
            SentinelTarget, "invoke", new_callable=AsyncMock
        ) as mock_invoke:
            mock_invoke.return_value = {"ok": 1}
            result = stub.remote(prompt="hi")

        assert result == {"ok": 1}
        mock_invoke.assert_awaited_once_with({"input": {"prompt": "hi"}})

    def test_queue_stub_with_options(self):
        stub = runpod.Queue(app="other-app", name="q")
        bound = stub.with_options(webhook="https://hook", ttl=1000)
        assert bound is not stub
        assert stub._job_options == {}
        with patch.object(
            SentinelTarget, "invoke", new_callable=AsyncMock
        ) as mock_invoke:
            mock_invoke.return_value = {"ok": 1}
            bound.remote(prompt="hi")

        mock_invoke.assert_awaited_once_with(
            {
                "input": {"prompt": "hi"},
                "webhook": "https://hook",
                "policy": {"ttl": 1000},
            }
        )

    def test_queue_stub_spawn_returns_job(self):
        stub = runpod.Queue(app="other-app", name="q")
        with patch.object(
            SentinelTarget, "submit", new_callable=AsyncMock
        ) as mock_submit:
            mock_submit.return_value = {"id": "job-1", "status": "IN_QUEUE"}
            job = stub.spawn(prompt="hi")

        assert isinstance(job, runpod.Job)
        assert job.id == "job-1"

    def test_queue_stub_stream(self):
        stub = runpod.Queue(app="other-app", name="q")

        async def fake_stream(self, job_id, *, timeout=300.0):
            for chunk in ("x", "y"):
                yield chunk

        with (
            patch.object(
                SentinelTarget, "submit", new_callable=AsyncMock
            ) as mock_submit,
            patch.object(SentinelTarget, "stream_job", fake_stream),
        ):
            mock_submit.return_value = {"id": "job-1", "status": "IN_QUEUE"}
            chunks = list(stub.stream(prompt="hi"))

        assert chunks == ["x", "y"]

    def test_queue_stub_reconnects_to_job(self):
        stub = runpod.Queue(app="other-app", name="q")
        job = stub.job("job-1")

        assert isinstance(job, runpod.Job)
        assert job.id == "job-1"

    def test_api_stub_http(self):
        stub = runpod.Api(app="other-app", name="api")
        with patch.object(
            SentinelTarget, "request", new_callable=AsyncMock
        ) as mock_request:
            mock_request.return_value = {"status": "healthy"}
            result = stub.get("/health")

        assert result == {"status": "healthy"}
        mock_request.assert_awaited_once_with("GET", "/health", None)


class TestSyncBridge:
    def test_waits_across_poll_timeouts(self):
        async def slow():
            await asyncio.sleep(0.45)
            return "complete"

        assert block(slow()) == "complete"

    @pytest.mark.timeout(5)
    def test_propagates_operation_timeout(self):
        async def fail():
            raise asyncio.TimeoutError("operation deadline")

        with pytest.raises(asyncio.TimeoutError):
            block(fail())

    @pytest.mark.parametrize("bounded", [False, True])
    def test_interrupt_waits_for_cleanup_and_preserves_first_signal(self, bounded):
        script = """
import asyncio
import os
import signal
import threading
from runpod.apps import context

started = threading.Event()
cleaning = threading.Event()
finished = threading.Event()
if BOUNDED:
    context.BRIDGE_CLEANUP_TIMEOUT = 0.05

async def operation():
    started.set()
    try:
        await asyncio.Future()
    finally:
        cleaning.set()
        await asyncio.sleep(1 if BOUNDED else 0.4)
        finished.set()

def interrupt():
    assert started.wait(5)
    os.kill(os.getpid(), signal.SIGINT)
    assert cleaning.wait(5)
    os.kill(os.getpid(), signal.SIGINT)

threading.Thread(target=interrupt, daemon=True).start()
try:
    context.block(operation())
except KeyboardInterrupt:
    assert cleaning.is_set()
    assert finished.is_set() == (not BOUNDED)
else:
    raise AssertionError("interruption was swallowed")
"""
        result = subprocess.run(
            [sys.executable, "-c", f"BOUNDED = {bounded!r}\n" + script],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert result.returncode == 0, result.stderr

    @pytest.mark.timeout(5)
    def test_interrupt_while_scheduling_waits_for_cleanup(self, monkeypatch):
        """a signal can land before scheduling returns, with the operation running."""
        started = threading.Event()
        finished = threading.Event()

        async def operation():
            started.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0.1)
                finished.set()

        schedule = asyncio.run_coroutine_threadsafe

        def interrupted_after_scheduling(coro, loop):
            schedule(coro, loop)
            assert started.wait(5)
            raise KeyboardInterrupt

        monkeypatch.setattr(
            asyncio, "run_coroutine_threadsafe", interrupted_after_scheduling
        )

        with pytest.raises(KeyboardInterrupt):
            block(operation())
        assert finished.is_set()

    @pytest.mark.timeout(5)
    def test_second_interrupt_while_requesting_cancel_keeps_waiting(self, monkeypatch):
        """a second signal can land while the cancel request is returning."""
        started = threading.Event()
        cleaning = threading.Event()
        finished = threading.Event()

        async def operation():
            started.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await asyncio.sleep(0.1)
                finished.set()

        schedule = asyncio.run_coroutine_threadsafe

        def interrupted_after_scheduling(coro, loop):
            schedule(coro, loop)
            assert started.wait(5)
            raise KeyboardInterrupt("first")

        loop = _LoopThread._ensure_loop()
        request = loop.call_soon_threadsafe
        second_raised = threading.Event()

        def interrupted_after_cancel_request(callback, *args):
            handle = request(callback, *args)
            if callback.__name__ == "cancel" and not second_raised.is_set():
                second_raised.set()
                assert cleaning.wait(5)
                raise KeyboardInterrupt("second")
            return handle

        monkeypatch.setattr(
            asyncio, "run_coroutine_threadsafe", interrupted_after_scheduling
        )
        monkeypatch.setattr(
            loop, "call_soon_threadsafe", interrupted_after_cancel_request
        )

        with pytest.raises(KeyboardInterrupt) as raised:
            block(operation())
        assert raised.value.args == ("first",)
        assert finished.is_set()
        assert second_raised.is_set()

    @pytest.mark.timeout(5)
    def test_cleanup_on_closed_loop_waits_without_busy_spin(self, monkeypatch):
        """a closed loop rejects the cancel request once; cleanup still waits."""
        cleanup_timeout = 0.3
        monkeypatch.setattr(
            "runpod.apps.context.BRIDGE_CLEANUP_TIMEOUT", cleanup_timeout
        )
        loop = asyncio.new_event_loop()
        loop.close()
        request = loop.call_soon_threadsafe
        attempts = []

        def counted_request(callback, *args):
            attempts.append(callback)
            return request(callback, *args)

        monkeypatch.setattr(loop, "call_soon_threadsafe", counted_request)

        started = time.monotonic()
        _LoopThread._await_cleanup(loop, lambda: None, threading.Event())
        elapsed = time.monotonic() - started

        assert len(attempts) == 1
        assert elapsed >= cleanup_timeout

    @pytest.mark.timeout(5)
    def test_interrupt_before_scheduling_releases_operation(self, monkeypatch):
        """a signal before the operation is queued must not wait out cleanup."""

        async def operation():
            return "never runs"

        def interrupted_before_scheduling(coro, loop):
            raise KeyboardInterrupt

        monkeypatch.setattr(
            asyncio, "run_coroutine_threadsafe", interrupted_before_scheduling
        )
        coro = operation()

        with pytest.raises(KeyboardInterrupt):
            block(coro)
        assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED

    def test_remote_inside_running_loop(self, monkeypatch):
        """calling sync .remote() from inside an event loop must not raise."""
        import asyncio

        for var in ("RUNPOD_ENDPOINT_ID", "RUNPOD_POD_ID", "RUNPOD_DEV_SESSION"):
            monkeypatch.delenv(var, raising=False)
        app = App("my-app")

        @app.queue(name="q")
        def q(x):
            return x

        with patch.object(
            SentinelTarget, "invoke", new_callable=AsyncMock
        ) as mock_invoke:
            mock_invoke.return_value = "bridged"

            async def caller():
                return q.remote(1)

            result = asyncio.run(caller())

        assert result == "bridged"


class TestModuleSourceShipping:
    def test_whole_module_ships(self, tmp_path):
        import importlib.util

        mod_file = tmp_path / "shipmod.py"
        mod_file.write_text(
            "import asyncio\n"
            "from pathlib import Path\n"
            "\n"
            "GREETING = 'hello'\n"
            "\n"
            "async def waiter():\n"
            "    await asyncio.sleep(0)\n"
            "    return f'{GREETING} {Path(\"x\")}'\n"
            "\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit('main guard must not run')\n"
        )
        spec = importlib.util.spec_from_file_location("shipmod", mod_file)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules["shipmod"] = mod
        try:
            from runpod.apps.serialization import get_function_source

            source = get_function_source(mod.waiter)
            # the entire module ships: imports and globals included
            assert "import asyncio" in source
            assert "GREETING = 'hello'" in source

            # executes like deployed-mode module import: main guard inert
            namespace = {"__name__": "__runpod_live__"}
            exec(source, namespace)
            import asyncio as aio

            assert aio.run(namespace["waiter"]()) == "hello x"
        finally:
            sys.modules.pop("shipmod", None)

    def test_pickled_result_is_rejected_without_importing_remote_modules(
        self, monkeypatch
    ):
        import base64
        import builtins
        import pickle

        from runpod.apps.serialization import unwrap_function_response

        class FakePickle:
            def __reduce__(self):
                return (__import__, ("nonexistent_pkg_xyz",))

        payload = base64.b64encode(pickle.dumps(FakePickle())).decode()
        real_import = builtins.__import__
        imported = []

        def track_import(name, *args, **kwargs):
            if name == "nonexistent_pkg_xyz":
                imported.append(name)
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", track_import)
        with pytest.raises(RemoteExecutionError, match="must use json_result"):
            unwrap_function_response({"success": True, "result": payload})
        assert imported == []
