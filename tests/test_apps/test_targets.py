"""unit tests for invocation targets and their helpers."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, patch

import pytest

from runpod.apps.errors import RemoteExecutionError
from runpod.apps.spec import ResourceKind, ResourceSpec
from runpod.apps.targets import (
    SENTINEL_ID,
    LiveTarget,
    SentinelTarget,
    _api_key,
    _headers,
    _lb_domain,
    _wait_terminal,
    args_to_input,
    unwrap_job_output,
)


class TestApiKey:
    def test_env_var(self, monkeypatch):
        monkeypatch.setenv("RUNPOD_API_KEY", "sk-env")
        assert _api_key() == "sk-env"

    def test_module_fallback(self, monkeypatch):
        import runpod

        monkeypatch.delenv("RUNPOD_API_KEY", raising=False)
        monkeypatch.setattr(runpod, "api_key", "sk-module")
        assert _api_key() == "sk-module"

    def test_missing_raises(self, monkeypatch):
        import runpod

        monkeypatch.delenv("RUNPOD_API_KEY", raising=False)
        monkeypatch.setattr(runpod, "api_key", None)
        with pytest.raises(RuntimeError, match="rp login"):
            _api_key()


class TestUrlHelpers:
    def test_lb_domain(self, monkeypatch):
        import runpod

        monkeypatch.setattr(runpod, "endpoint_url_base", "https://api.runpod.ai/v2")
        assert _lb_domain() == "api.runpod.ai"

    def test_headers(self, monkeypatch):
        monkeypatch.setenv("RUNPOD_API_KEY", "sk-test")
        headers = _headers({"X-Extra": "1"})
        assert headers["Authorization"] == "Bearer sk-test"
        assert headers["X-Extra"] == "1"


class TestArgsToInput:
    def test_positional_mapping(self):
        def fn(a, b, c=3):
            pass

        assert args_to_input(fn, (1, 2), {}) == {"a": 1, "b": 2}

    def test_kwargs_merge(self):
        def fn(a, b):
            pass

        assert args_to_input(fn, (1,), {"b": 2}) == {"a": 1, "b": 2}

    def test_duplicate_argument_rejected(self):
        def fn(a):
            return a

        with pytest.raises(TypeError, match="multiple values.*a"):
            args_to_input(fn, (1,), {"a": 2})

    def test_too_many_positional(self):
        def fn(a):
            pass

        with pytest.raises(TypeError, match="positional"):
            args_to_input(fn, (1, 2), {})

    def test_empty_marker(self):
        def fn():
            pass

        assert args_to_input(fn, (), {}) == {"__empty": True}


class TestUnwrapJobOutput:
    def test_completed(self):
        assert unwrap_job_output({"status": "COMPLETED", "output": {"x": 1}}) == {
            "x": 1
        }

    def test_failed_status(self):
        with pytest.raises(RemoteExecutionError, match="boom"):
            unwrap_job_output({"status": "FAILED", "error": "boom"})

    def test_error_in_output(self):
        with pytest.raises(RemoteExecutionError, match="oops"):
            unwrap_job_output({"status": "COMPLETED", "output": {"error": "oops"}})

    def test_failed_generator_preserves_error(self):
        with pytest.raises(RemoteExecutionError, match="generator broke"):
            unwrap_job_output(
                {
                    "status": "FAILED",
                    "output": [
                        {"success": True, "json_result": 1},
                        {"success": False, "error": "generator broke"},
                    ],
                }
            )

    @pytest.mark.parametrize("output", [None, [], "partial", 3])
    def test_failed_non_mapping_output(self, output):
        with pytest.raises(RemoteExecutionError):
            unwrap_job_output({"status": "FAILED", "output": output})

    def test_missing_output_returns_data(self):
        data = {"status": "COMPLETED", "value": 7}
        assert unwrap_job_output(data) == data


class TestWaitTerminal:
    async def test_immediate_terminal(self):
        data = {"id": "j1", "status": "COMPLETED", "output": 1}
        result = await _wait_terminal("http://x", data, {}, timeout=5)
        assert result is data

    async def test_polls_to_completion(self):
        polls = [
            {"id": "j1", "status": "IN_PROGRESS"},
            {"id": "j1", "status": "COMPLETED", "output": 2},
        ]
        seen = []
        with (
            patch(
                "runpod.apps.targets._get_json",
                AsyncMock(side_effect=polls),
            ),
            patch("asyncio.sleep", AsyncMock()),
        ):
            result = await _wait_terminal(
                "http://x",
                {"id": "j1", "status": "IN_QUEUE"},
                {},
                timeout=30,
                on_status=seen.append,
            )
        assert result["status"] == "COMPLETED"
        assert len(seen) == 3

    async def test_no_job_id_raises(self):
        with pytest.raises(RemoteExecutionError, match="missing a job id"):
            await _wait_terminal("http://x", {"status": "IN_QUEUE"}, {}, timeout=5)

    async def test_timeout(self):
        with (
            patch(
                "runpod.apps.targets._get_json",
                AsyncMock(return_value={"id": "j1", "status": "IN_PROGRESS"}),
            ),
            patch("asyncio.sleep", AsyncMock()),
            patch("time.monotonic", side_effect=[0, 100, 200]),
        ):
            with pytest.raises(TimeoutError, match="did not complete"):
                await _wait_terminal(
                    "http://x",
                    {"id": "j1", "status": "IN_QUEUE"},
                    {},
                    timeout=10,
                )


@pytest.fixture
def local_endpoint(monkeypatch):
    """local http server standing in for the serverless data plane."""
    state = {"requests": [], "responses": {}, "headers": {}}

    class Handler(BaseHTTPRequestHandler):
        def _respond(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            state["requests"].append(
                {
                    "path": self.path,
                    "method": self.command,
                    "headers": dict(self.headers),
                    "body": json.loads(body) if body else None,
                }
            )
            path = self.path.split("?", 1)[0]
            reply = state["responses"].get(
                path, {"status": "COMPLETED", "output": {"ok": True}}
            )
            payload = json.dumps(reply).encode()
            status = 200
            if any(
                self.headers.get(key) != value
                for key, value in state["headers"].items()
            ):
                status = 404
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_PUT = _respond

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    import runpod

    monkeypatch.setenv("RUNPOD_API_KEY", "sk-test")
    monkeypatch.setattr(
        runpod,
        "endpoint_url_base",
        f"http://127.0.0.1:{server.server_address[1]}",
    )
    server.state = state
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture(params=["sentinel", "live"])
def invocation_target(local_endpoint, request):
    kind = request.param
    if kind == "sentinel":
        target = SentinelTarget("demo", "production", "chat")
        endpoint = SENTINEL_ID
        local_endpoint.state["headers"] = {
            "X-Flash-App": "demo",
            "X-Flash-Environment": "production",
            "X-Flash-Endpoint": "chat",
        }
    else:
        target = LiveTarget("ep123", "chat")
        endpoint = "ep123"
    return target, endpoint


async def test_fast_invocation_returns_without_polling(
    local_endpoint, invocation_target
):
    target, endpoint = invocation_target
    local_endpoint.state["responses"][f"/{endpoint}/runsync"] = {
        "id": "sync-job",
        "status": "COMPLETED",
        "output": {"answer": 42},
    }
    local_endpoint.state["responses"][f"/{endpoint}/run"] = {
        "id": "async-job",
        "status": "IN_QUEUE",
    }

    assert await target.invoke({"input": {}}, timeout=10) == {"answer": 42}
    assert len(local_endpoint.state["requests"]) == 1


async def test_sync_wait_hands_off_the_same_job(local_endpoint, invocation_target):
    target, endpoint = invocation_target
    responses = local_endpoint.state["responses"]
    responses[f"/{endpoint}/runsync"] = {"id": "sync-job", "status": "IN_QUEUE"}
    responses[f"/{endpoint}/status/sync-job"] = {
        "id": "sync-job",
        "status": "COMPLETED",
        "output": {"answer": 42},
    }

    assert await target.invoke({"input": {}}, timeout=10) == {"answer": 42}
    submissions = [
        request
        for request in local_endpoint.state["requests"]
        if request["method"] == "POST"
    ]
    assert len(submissions) == 1


class TestSentinelTarget:

    async def test_submit_and_wait(self, local_endpoint):
        local_endpoint.state["responses"][f"/{SENTINEL_ID}/run"] = {
            "id": "j1",
            "status": "IN_QUEUE",
        }
        local_endpoint.state["responses"][f"/{SENTINEL_ID}/status/j1"] = {
            "id": "j1",
            "status": "COMPLETED",
            "output": 42,
        }
        target = SentinelTarget("demo", "default", "chat")
        job = await target.submit({"input": {}})
        assert job["id"] == "j1"
        assert await target.wait(job, timeout=10) == 42

    async def test_job_operations(self, local_endpoint):
        local_endpoint.state["responses"][f"/{SENTINEL_ID}/status/j1"] = {
            "id": "j1",
            "status": "IN_PROGRESS",
        }
        local_endpoint.state["responses"][f"/{SENTINEL_ID}/cancel/j1"] = {
            "id": "j1",
            "status": "CANCELLED",
        }
        local_endpoint.state["responses"][f"/{SENTINEL_ID}/retry/j1"] = {
            "id": "j1",
            "status": "IN_QUEUE",
        }
        target = SentinelTarget("demo", "production", "chat")

        assert (await target.job_status("j1"))["status"] == "IN_PROGRESS"
        assert (await target.cancel_job("j1"))["status"] == "CANCELLED"
        assert (await target.retry_job("j1"))["status"] == "IN_QUEUE"

        requests = local_endpoint.state["requests"]
        assert [request["path"] for request in requests] == [
            f"/{SENTINEL_ID}/status/j1",
            f"/{SENTINEL_ID}/cancel/j1",
            f"/{SENTINEL_ID}/retry/j1",
        ]
        assert requests[0]["headers"]["X-Flash-Environment"] == "production"

    async def test_stream_job(self, local_endpoint):
        local_endpoint.state["responses"][f"/{SENTINEL_ID}/stream/j1"] = {
            "status": "COMPLETED",
            "stream": [{"output": "a"}, {"output": "b"}],
        }
        target = SentinelTarget("demo", "default", "chat")

        chunks = [c async for c in target.stream_job("j1", timeout=10)]
        assert chunks == ["a", "b"]
        request = local_endpoint.state["requests"][0]
        assert request["path"] == f"/{SENTINEL_ID}/stream/j1"
        assert request["headers"]["X-Flash-App"] == "demo"

    async def test_stream_job_failed(self, local_endpoint):
        local_endpoint.state["responses"][f"/{SENTINEL_ID}/stream/j1"] = {
            "status": "FAILED",
            "error": "boom",
        }
        target = SentinelTarget("demo", "default", "chat")

        with pytest.raises(RemoteExecutionError, match="boom"):
            async for _ in target.stream_job("j1", timeout=10):
                pass

    def test_payload_is_plain_kwargs(self):
        target = SentinelTarget("demo", "default", "chat")

        def fn(prompt):
            pass

        payload = target.build_payload(
            fn, ResourceSpec(kind=ResourceKind.QUEUE, name="chat"), ("hi",), {}
        )
        assert payload == {"input": {"prompt": "hi"}}


@pytest.fixture
async def live_api_server(monkeypatch):
    import aiohttp
    from aiohttp import web
    from yarl import URL

    state = {"uploads": 0, "calls": 0, "reject_sync": False, "ready": False}
    entered = asyncio.Event()
    release = asyncio.Event()

    async def sync(request):
        state["uploads"] += 1
        entered.set()
        await release.wait()
        if state["reject_sync"]:
            state["reject_sync"] = False
            raise web.HTTPServiceUnavailable()
        await request.read()
        state["ready"] = True
        return web.json_response({"status": "synced"})

    async def calculate(request):
        state["calls"] += 1
        if not state["ready"]:
            raise web.HTTPConflict()
        body = await request.json()
        return web.json_response({"result": body["value"] * 2})

    app = web.Application()
    app.router.add_post("/_runpod/sync", sync)
    app.router.add_post("/calculate", calculate)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    original_request = aiohttp.ClientSession._request

    async def local_request(session, method, url, **kwargs):
        local_url = URL(url).with_scheme("http").with_host("127.0.0.1").with_port(port)
        return await original_request(session, method, local_url, **kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "_request", local_request)
    monkeypatch.setenv("RUNPOD_API_KEY", "test-key")
    monkeypatch.setattr(
        "runpod.apps.serialization.get_function_source",
        lambda target: "def calculate(value):\n    return value * 2\n",
    )
    try:
        yield state, entered, release
    finally:
        release.set()
        await runner.cleanup()


class TestLiveTarget:
    def _spec(self):
        return ResourceSpec(kind=ResourceKind.QUEUE, name="chat")

    def test_payload_carries_source(self):
        target = LiveTarget("ep123", "chat")

        def fn(prompt):
            return prompt

        payload = target.build_payload(fn, self._spec(), ("hi",), {})
        body = payload["input"]
        assert body["function_name"] == "fn"
        assert "def fn(" in body["function_code"]

    def test_payload_args_are_plain_json(self):
        target = LiveTarget("ep123", "chat")

        def fn(prompt, n):
            return prompt

        payload = target.build_payload(fn, self._spec(), ("hi",), {"n": 2})
        body = payload["input"]
        assert body["args"] == ["hi"]
        assert body["kwargs"] == {"n": 2}
        assert body["serialization_format"] == "json"

    def test_payload_rejects_non_json_args(self):
        target = LiveTarget("ep123", "chat")

        def fn(x):
            return x

        with pytest.raises(TypeError, match="json-serializable"):
            target.build_payload(fn, self._spec(), (object(),), {})

    def test_unwrap_success_response(self):
        target = LiveTarget("ep123", "chat")
        output = {"success": True, "result": None, "json_result": {"x": 1}}
        assert target.unwrap({"status": "COMPLETED", "output": output}) == {"x": 1}

    def test_unwrap_failure_raises(self):
        target = LiveTarget("ep123", "chat")
        output = {"success": False, "error": "worker exploded"}
        with pytest.raises(RemoteExecutionError, match="worker exploded"):
            target.unwrap({"status": "COMPLETED", "output": output})

    def test_unwrap_passthrough(self):
        target = LiveTarget("ep123", "chat")
        assert target.unwrap({"status": "COMPLETED", "output": {"plain": 1}}) == {
            "plain": 1
        }

    def test_unwrap_aggregated_plain_function(self):
        # live handlers aggregate; a plain function is one unmarked envelope
        target = LiveTarget("ep123", "chat")
        output = [{"success": True, "json_result": {"x": 1}}]
        assert target.unwrap({"status": "COMPLETED", "output": output}) == {"x": 1}

    def test_unwrap_aggregated_generator(self):
        target = LiveTarget("ep123", "chat")
        output = [
            {"success": True, "__stream__": True, "json_result": "a"},
            {"success": True, "__stream__": True, "json_result": "b"},
        ]
        assert target.unwrap({"status": "COMPLETED", "output": output}) == ["a", "b"]

    async def test_stream_job_unwraps_chunks(self, local_endpoint):
        local_endpoint.state["responses"]["/ep123/stream/j1"] = {
            "status": "COMPLETED",
            "stream": [
                {"output": {"success": True, "__stream__": True, "json_result": "a"}},
                {"output": {"success": True, "__stream__": True, "json_result": "b"}},
            ],
        }
        target = LiveTarget("ep123", "chat")

        chunks = [c async for c in target.stream_job("j1", timeout=10)]
        assert chunks == ["a", "b"]

    async def test_job_operations(self, local_endpoint):
        local_endpoint.state["responses"]["/ep123/status/j1"] = {
            "id": "j1",
            "status": "IN_PROGRESS",
        }
        local_endpoint.state["responses"]["/ep123/cancel/j1"] = {
            "id": "j1",
            "status": "CANCELLED",
        }
        local_endpoint.state["responses"]["/ep123/retry/j1"] = {
            "id": "j1",
            "status": "IN_QUEUE",
        }
        target = LiveTarget("ep123", "chat")

        assert (await target.job_status("j1"))["status"] == "IN_PROGRESS"
        assert (await target.cancel_job("j1"))["status"] == "CANCELLED"
        assert (await target.retry_job("j1"))["status"] == "IN_QUEUE"

    async def test_concurrent_requests_share_completed_source_sync(
        self, live_api_server
    ):
        state, entered, release = live_api_server
        target = LiveTarget("ep123", "calculate")
        target.attach_source(self._spec, "calculate", self._spec())
        first = asyncio.create_task(target.request("POST", "/calculate", {"value": 3}))
        await entered.wait()
        second = asyncio.create_task(target.request("POST", "/calculate", {"value": 5}))
        await asyncio.sleep(0)
        assert state["calls"] == 0
        release.set()
        assert await asyncio.gather(first, second) == [{"result": 6}, {"result": 10}]
        assert state["uploads"] == 1

    @pytest.fixture
    def request_monitors(self, monkeypatch):
        monitors = []

        class Monitor:
            def __init__(self, endpoint_id, resource_name, events, api=None, **kwargs):
                self.kwargs = kwargs
                self.started = 0
                self.stopped = 0
                monitors.append(self)

            async def start(self):
                self.started += 1

            async def stop(self):
                self.stopped += 1

        monkeypatch.setattr("runpod.apps.monitor.WorkerMonitor", Monitor)
        return monitors

    async def test_api_request_observes_workers(
        self, live_api_server, request_monitors
    ):
        _, _, release = live_api_server
        release.set()
        target = LiveTarget("ep123", "calculate", events=object())
        target.attach_source(self._spec, "calculate", self._spec())

        assert await target.request("POST", "/calculate", {"value": 3}) == {"result": 6}
        assert await target.request("POST", "/calculate", {"value": 4}) == {"result": 8}

        assert [m.kwargs for m in request_monitors] == [{"follow_pool": True}] * 2
        assert [(m.started, m.stopped) for m in request_monitors] == [(1, 1), (1, 1)]

    async def test_overlapping_api_requests_share_one_monitor(
        self, live_api_server, request_monitors
    ):
        _, entered, release = live_api_server
        target = LiveTarget("ep123", "calculate", events=object())
        target.attach_source(self._spec, "calculate", self._spec())
        first = asyncio.create_task(target.request("POST", "/calculate", {"value": 3}))
        await entered.wait()
        second = asyncio.create_task(target.request("POST", "/calculate", {"value": 5}))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)

        (monitor,) = request_monitors
        assert (monitor.started, monitor.stopped) == (1, 1)

    async def test_failed_api_request_stops_the_monitor(
        self, live_api_server, request_monitors
    ):
        from runpod.apps import AppHTTPError

        state, _, release = live_api_server
        state["reject_sync"] = True
        release.set()
        target = LiveTarget("ep123", "calculate", events=object())
        target.attach_source(self._spec, "calculate", self._spec())
        with pytest.raises(AppHTTPError):
            await target.request("POST", "/calculate", {"value": 7})

        (monitor,) = request_monitors
        assert (monitor.started, monitor.stopped) == (1, 1)

    async def test_api_request_without_event_sink_skips_monitoring(
        self, live_api_server, request_monitors
    ):
        _, _, release = live_api_server
        release.set()
        target = LiveTarget("ep123", "calculate")
        target.attach_source(self._spec, "calculate", self._spec())

        assert await target.request("POST", "/calculate", {"value": 3}) == {"result": 6}
        assert request_monitors == []

    async def test_failed_source_sync_prevents_execution_and_can_retry(
        self, live_api_server
    ):
        from runpod.apps import AppHTTPError

        state, _, release = live_api_server
        state["reject_sync"] = True
        release.set()
        target = LiveTarget("ep123", "calculate")
        target.attach_source(self._spec, "calculate", self._spec())
        with pytest.raises(AppHTTPError):
            await target.request("POST", "/calculate", {"value": 7})
        assert state["calls"] == 0
        assert await target.request("POST", "/calculate", {"value": 7}) == {
            "result": 14
        }
        assert state["uploads"] == 2
        assert state["calls"] == 1
