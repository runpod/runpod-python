"""worker monitor: metrics transitions, log attach, event emission."""

import asyncio
from unittest.mock import AsyncMock, patch

from runpod.apps.monitor import WorkerMonitor, emit, format_worker_counts


class Sink:
    def __init__(self):
        self.events = []

    def worker_status(self, name, counts):
        self.events.append(("worker_status", name, counts))

    def worker_ready(self, name, worker_id):
        self.events.append(("worker_ready", name, worker_id))

    def worker_log(self, name, line):
        self.events.append(("worker_log", name, line))


class TestEmit:
    def test_missing_handler_skipped(self):
        emit(object(), "nope", 1)

    def test_none_sink_skipped(self):
        emit(None, "anything")

    def test_handler_called(self):
        sink = Sink()
        emit(sink, "worker_ready", "calc", "w1")
        assert sink.events == [("worker_ready", "calc", "w1")]

    def test_handler_errors_swallowed(self):
        class Bad:
            def worker_ready(self, *a):
                raise RuntimeError("render bug")

        emit(Bad(), "worker_ready", "calc", "w1")


class TestFormatWorkerCounts:
    def test_only_nonzero(self):
        s = format_worker_counts({"initializing": 1, "ready": 2, "throttled": 0})
        assert s == "1 initializing, 2 ready"

    def test_empty(self):
        assert format_worker_counts({"ready": 0}) == "no workers"


class TestOnStatus:
    def test_worker_id_triggers_ready_and_stream(self):
        sink = Sink()
        monitor = WorkerMonitor("ep1", "calc", sink)

        async def run():
            with patch(
                "runpod.apps.monitor.PodLogStream.attach"
            ) as attach, patch(
                "runpod.apps.monitor.PodLogStream.stop",
                return_value=asyncio.sleep(0),
            ):
                monitor.on_status({"workerId": "w123", "status": "IN_PROGRESS"})
                monitor.on_status({"workerId": "w123", "status": "IN_PROGRESS"})
                # one stream per worker, not per status payload
                assert attach.call_count == 1
                await monitor.stop()

        asyncio.run(run())
        assert sink.events == [("worker_ready", "calc", "w123")]

    def test_no_worker_id_no_events(self):
        sink = Sink()
        monitor = WorkerMonitor("ep1", "calc", sink)
        monitor.on_status({"status": "IN_QUEUE"})
        assert sink.events == []


class TestReportCounts:
    def test_first_steady_snapshot_suppressed(self):
        sink = Sink()
        monitor = WorkerMonitor("ep1", "calc", sink)
        monitor._report_counts({"summary": {"idle": 2, "running": 1}})
        assert sink.events == []

    def test_first_snapshot_with_initializing_reported(self):
        sink = Sink()
        monitor = WorkerMonitor("ep1", "calc", sink)
        monitor._report_counts({"summary": {"initializing": 1}})
        assert len(sink.events) == 1
        assert sink.events[0][2]["initializing"] == 1

    def test_transition_reported_once(self):
        sink = Sink()
        monitor = WorkerMonitor("ep1", "calc", sink)
        monitor._report_counts({"summary": {"initializing": 1}})
        monitor._report_counts({"summary": {"initializing": 1}})
        monitor._report_counts({"summary": {"idle": 1}})
        assert len(sink.events) == 2
        assert sink.events[1][2]["ready"] == 1

    def test_malformed_payload_ignored(self):
        sink = Sink()
        monitor = WorkerMonitor("ep1", "calc", sink)
        monitor._report_counts({"summary": None})
        monitor._report_counts({})
        assert sink.events == []


class TestFollowPool:
    def _monitor(self, sink, api=None):
        return WorkerMonitor("ep1", "chat", sink, api=api, follow_pool=True)

    def test_warm_pool_followed_without_announcement(self):
        sink = Sink()
        monitor = self._monitor(sink)
        listing = {
            "workers": [
                {"id": "w1", "status": "RUNNING"},
                {"id": "w2", "status": "IDLE"},
                {"id": "w3", "status": "INITIALIZING"},
            ]
        }
        with patch("runpod.apps.monitor.PodLogStream.attach") as attach:
            monitor._attach_pool(listing)
            monitor._attach_pool(listing)

        assert attach.call_count == 2
        assert set(monitor._streams) == {"w1", "w2"}
        assert sink.events == []

    def test_logs_shown_from_request_start(self):
        monitor = self._monitor(Sink())
        with patch("runpod.apps.monitor.PodLogStream.attach"):
            monitor._attach_pool({"workers": [{"id": "w1", "status": "RUNNING"}]})

        assert monitor._streams["w1"]._since == monitor._since

    def test_cold_start_end_announced(self):
        sink = Sink()
        monitor = self._monitor(sink)
        with patch("runpod.apps.monitor.PodLogStream.attach"):
            monitor._attach_pool({"workers": [{"id": "w1", "status": "INITIALIZING"}]})
            assert sink.events == []
            monitor._attach_pool({"workers": [{"id": "w1", "status": "RUNNING"}]})
            monitor._attach_pool(
                {
                    "workers": [
                        {"id": "w1", "status": "RUNNING"},
                        {"id": "w2", "status": "RUNNING"},
                    ]
                }
            )

        assert sink.events == [("worker_ready", "chat", "w1")]
        assert set(monitor._streams) == {"w1", "w2"}

    def test_malformed_listing_ignored(self):
        sink = Sink()
        monitor = self._monitor(sink)
        monitor._attach_pool({})
        monitor._attach_pool({"workers": [None, {"status": "RUNNING"}]})
        assert monitor._streams == {}

    async def test_poller_follows_listed_workers(self):
        sink = Sink()
        api = AsyncMock()
        polled = asyncio.Event()

        async def workers(endpoint_id):
            polled.set()
            return {
                "summary": {"running": 1},
                "workers": [{"id": "w1", "status": "RUNNING"}],
            }

        api.endpoint_workers.side_effect = workers
        monitor = self._monitor(sink, api)
        with (
            patch("runpod.apps.monitor.PodLogStream.attach") as attach,
            patch("runpod.apps.monitor.PodLogStream.stop", AsyncMock()) as stop,
        ):
            await monitor.start()
            await asyncio.wait_for(polled.wait(), timeout=1)
            await asyncio.sleep(0)
            await monitor.stop()

        assert attach.call_count == 1
        assert stop.await_count == 1
        assert api.endpoint_workers.await_count == 1

    async def test_request_shorter_than_first_poll_still_collects_output(self):
        api = AsyncMock()
        api.endpoint_workers.return_value = {
            "workers": [{"id": "w1", "status": "RUNNING"}]
        }
        monitor = self._monitor(Sink(), api)
        with (
            patch("runpod.apps.monitor.PodLogStream.attach"),
            patch("runpod.apps.monitor.PodLogStream.stop", AsyncMock()) as stop,
        ):
            await monitor.stop()

        assert set(monitor._streams) == {"w1"}
        assert stop.await_count == 1

    async def test_failed_listing_on_stop_ignored(self):
        api = AsyncMock()
        api.endpoint_workers.side_effect = RuntimeError("503")
        monitor = self._monitor(Sink(), api)
        await monitor.stop()
        assert monitor._streams == {}

    async def test_job_monitor_ignores_worker_listing(self):
        api = AsyncMock()
        polled = asyncio.Event()

        async def workers(endpoint_id):
            polled.set()
            return {
                "summary": {"running": 1},
                "workers": [{"id": "w1", "status": "RUNNING"}],
            }

        api.endpoint_workers.side_effect = workers
        monitor = WorkerMonitor("ep1", "calc", Sink(), api=api)
        await monitor.start()
        await asyncio.wait_for(polled.wait(), timeout=1)
        await asyncio.sleep(0)
        await monitor.stop()

        assert monitor._streams == {}
        assert api.endpoint_workers.await_count == 1


class TestLineFiltering:
    def test_user_prints_pass_through(self):
        from runpod.apps.monitor import _filter_line

        assert _filter_line("hello world") == "hello world"
        assert _filter_line("42") == "42"

    def test_sdk_info_frames_hidden(self):
        from runpod.apps.monitor import _filter_line

        assert (
            _filter_line('{"requestId": null, "message": "Jobs in queue: 1", "level": "INFO"}')
            is None
        )
        assert (
            _filter_line('{"requestId": "abc", "message": "Started.", "level": "INFO"}')
            is None
        )

    def test_sdk_error_frames_surface_message(self):
        from runpod.apps.monitor import _filter_line

        assert (
            _filter_line('{"requestId": "abc", "message": "boom", "level": "ERROR"}')
            == "boom"
        )

    def test_non_frame_json_passes_through(self):
        from runpod.apps.monitor import _filter_line

        # user code printing json without the sdk frame shape
        assert _filter_line('{"result": 5}') == '{"result": 5}'

    def test_api_server_info_lines_hidden(self):
        from runpod.apps.monitor import _filter_line

        for line in (
            "INFO:     Started server process [1]",
            "INFO:     Waiting for application startup.",
            "INFO:     Application startup complete.",
            "INFO:     Uvicorn running on http://0.0.0.0:80 (Press CTRL+C to quit)",
            'INFO:     100.64.0.76:37168 - "GET /ping HTTP/1.1" 200 OK',
            'INFO:     100.64.0.70:58832 - "POST /generate HTTP/1.1" 200 OK',
        ):
            assert _filter_line(line) is None

    def test_api_server_problems_and_user_lines_pass_through(self):
        from runpod.apps.monitor import _filter_line

        for line in (
            "ERROR:    Exception in ASGI application",
            "WARNING:  Invalid HTTP request received.",
            "INFO: loading model weights",
        ):
            assert _filter_line(line) == line


class TestPodLogStream:
    async def test_follow_emits_and_dedups(self):
        from runpod.apps.monitor import PodLogStream

        sink = Sink()
        events = [
            {"ts": "t1", "line": "hello"},
            {"ts": "t1", "line": "hello"},  # duplicate frame
            {"ts": "t2", "line": ""},  # blank filtered
            {"ts": "t3", "line": "world"},
        ]

        calls = {"n": 0}

        async def fake_stream(pod_id, **kwargs):
            if calls["n"]:
                # second attach: park forever so stop() cancels us
                await asyncio.sleep(3600)
            calls["n"] += 1
            for event in events:
                yield event

        stream = PodLogStream("pod1", "calc", sink)
        with patch("runpod.apps.logs.stream_pod_logs", fake_stream):
            stream.attach()
            await asyncio.sleep(0.05)
            await stream.stop()

        logs = [e for e in sink.events if e[0] == "worker_log"]
        assert logs == [
            ("worker_log", "calc", "hello"),
            ("worker_log", "calc", "world"),
        ]

    async def test_stop_snapshots_when_stream_never_attached(self):
        from datetime import datetime, timedelta, timezone

        from runpod.apps.monitor import PodLogStream

        sink = Sink()

        async def failing_stream(pod_id, **kwargs):
            raise RuntimeError("403")
            yield  # pragma: no cover

        stream = PodLogStream("pod1", "calc", sink)
        after = (
            datetime.now(timezone.utc) + timedelta(seconds=5)
        ).isoformat()
        snapshot = {
            "container": [f"{after} recovered output"],
            "system": [],
        }
        with (
            patch("runpod.apps.logs.stream_pod_logs", failing_stream),
            patch(
                "runpod.apps.logs.pod_logs",
                AsyncMock(return_value=snapshot),
            ),
        ):
            stream.attach()
            await asyncio.sleep(0.05)
            await stream.stop()

        logs = [e for e in sink.events if e[0] == "worker_log"]
        assert logs == [("worker_log", "calc", "recovered output")]

    async def test_snapshot_skips_lines_before_since(self):
        from runpod.apps.monitor import PodLogStream

        sink = Sink()
        stale = "2000-01-01T00:00:00.000000000Z old line"
        snapshot = {"container": [stale], "system": []}
        stream = PodLogStream("pod1", "calc", sink)
        with patch(
            "runpod.apps.logs.pod_logs",
            AsyncMock(return_value=snapshot),
        ):
            await stream._snapshot()

        assert sink.events == []

    async def test_attach_idempotent(self):
        from runpod.apps.monitor import PodLogStream

        async def parked(pod_id, **kwargs):
            await asyncio.sleep(3600)
            yield  # pragma: no cover

        stream = PodLogStream("pod1", "calc", Sink())
        with patch("runpod.apps.logs.stream_pod_logs", parked):
            stream.attach()
            first = stream._task
            stream.attach()
            assert stream._task is first
            stream._lines_emitted = 1  # skip the snapshot fallback
            await stream.stop()
        assert stream._task is None


class TestMonitorLifecycle:
    async def test_metrics_polling_reports_counts(self):
        sink = Sink()
        api = AsyncMock()
        polled = asyncio.Event()

        async def workers(endpoint_id):
            polled.set()
            return {"summary": {"initializing": 1, "idle": 2}}

        api.endpoint_workers.side_effect = workers
        monitor = WorkerMonitor("ep1", "calc", sink, api=api)
        await monitor.start()
        await asyncio.wait_for(polled.wait(), timeout=1)
        await monitor.stop()

        assert sink.events == [("worker_status", "calc", {
            "initializing": 1, "ready": 2, "running": 0,
            "throttled": 0, "unhealthy": 0,
        })]

