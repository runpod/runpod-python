import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from runpod.apps.monitor import WorkerMonitor, _filter_line
from runpod.apps.targets import LiveTarget


@pytest.fixture
def monitored_target(monkeypatch):
    target = LiveTarget("ep1", "api", events=object())
    monkeypatch.setattr(target._client, "http", AsyncMock(return_value={"ok": True}))
    monitors = []

    def create(**kwargs):
        monitor = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
        monitors.append(monitor)
        return monitor

    monkeypatch.setattr(target, "_monitor", create)
    return target, monitors


async def test_monitor_construction_failure_leaves_target_reusable(monitored_target):
    target, monitors = monitored_target
    create = target._monitor
    target._monitor = Mock(side_effect=RuntimeError("construction failed"))
    with pytest.raises(RuntimeError, match="construction failed"):
        await target.request("GET", "/")
    assert target._requests_in_flight == 0
    assert target._request_monitor is None
    target._monitor = create
    assert await target.request("GET", "/") == {"ok": True}
    monitors[0].stop.assert_awaited_once()


@pytest.mark.parametrize("cancel", [False, True])
async def test_monitor_start_failure_cleans_up(monitored_target, cancel):
    target, monitors = monitored_target
    monitor = target._monitor()
    monitor.start.side_effect = asyncio.CancelledError() if cancel else RuntimeError()
    target._monitor = Mock(return_value=monitor)
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await target.request("GET", "/")
    assert target._requests_in_flight == 0
    assert target._request_monitor is None
    monitor.stop.assert_awaited_once()
    target._client.http.assert_not_awaited()
    monitor.start.side_effect = None
    assert await target.request("GET", "/") == {"ok": True}


async def test_new_request_waits_for_stopping_monitor(monitored_target):
    target, monitors = monitored_target
    entered = asyncio.Event()
    release = asyncio.Event()
    create = target._monitor

    async def stop():
        entered.set()
        await release.wait()

    def create_monitor(**kwargs):
        monitor = create(**kwargs)
        if len(monitors) == 1:
            monitor.stop.side_effect = stop
        return monitor

    target._monitor = create_monitor
    first = asyncio.create_task(target.request("GET", "/"))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(target.request("GET", "/"))
    await asyncio.sleep(0)
    assert len(monitors) == 1
    assert target._request_monitor is monitors[0]
    target._client.http.assert_awaited_once()
    release.set()
    assert await asyncio.gather(first, second) == [{"ok": True}, {"ok": True}]
    assert len(monitors) == 2
    for monitor in monitors:
        monitor.stop.assert_awaited_once()
    assert target._requests_in_flight == 0
    assert target._request_monitor is None


async def test_cancelled_request_waiting_for_cleanup_does_not_change_count(
    monitored_target,
):
    target, monitors = monitored_target
    entered = asyncio.Event()
    release = asyncio.Event()
    monitor = target._monitor()
    target._monitor = Mock(return_value=monitor)

    async def stop():
        entered.set()
        await release.wait()

    monitor.stop.side_effect = stop
    first = asyncio.create_task(target.request("GET", "/"))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(target.request("GET", "/"))
    await asyncio.sleep(0)
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    release.set()
    await first
    assert target._requests_in_flight == 0
    assert target._request_monitor is None
    monitor.stop.assert_awaited_once()


@pytest.mark.parametrize("failure", [False, True])
async def test_cleanup_budget_preserves_request_result(
    monitored_target, monkeypatch, failure
):
    target, monitors = monitored_target
    monkeypatch.setattr(
        "runpod.apps.targets.REQUEST_MONITOR_STOP_TIMEOUT_SECONDS", 0.01
    )
    monitor = target._monitor()
    target._monitor = Mock(return_value=monitor)
    stopped = asyncio.Event()

    async def stop():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monitor.stop.side_effect = stop
    if failure:
        target._client.http.side_effect = ValueError("request failed")
        with pytest.raises(ValueError, match="request failed"):
            await asyncio.wait_for(target.request("GET", "/"), 0.5)
    else:
        assert await asyncio.wait_for(target.request("GET", "/"), 0.5) == {"ok": True}
    assert stopped.is_set()
    assert target._requests_in_flight == 0
    assert target._request_monitor is None


@pytest.mark.parametrize("slow_operation", ["listing", "snapshot"])
async def test_cleanup_budget_cancels_real_monitor_tasks(monkeypatch, slow_operation):
    target = LiveTarget("ep1", "api", events=object())
    api = SimpleNamespace(endpoint_workers=AsyncMock())
    monitor = WorkerMonitor("ep1", "api", object(), api=api, follow_pool=True)
    monkeypatch.setattr(target, "_monitor", Mock(return_value=monitor))
    monkeypatch.setattr(target._client, "http", AsyncMock(return_value="result"))
    monkeypatch.setattr(
        "runpod.apps.targets.REQUEST_MONITOR_STOP_TIMEOUT_SECONDS", 0.01
    )
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    if slow_operation == "listing":
        api.endpoint_workers.side_effect = slow
    else:
        api.endpoint_workers.return_value = {
            "workers": [{"id": "w1", "status": "RUNNING"}]
        }
        monkeypatch.setattr("runpod.apps.logs.pod_logs", slow)

        async def stream(*args, **kwargs):
            await asyncio.Event().wait()
            yield

        monkeypatch.setattr("runpod.apps.logs.stream_pod_logs", stream)

    before = asyncio.all_tasks()
    assert await asyncio.wait_for(target.request("GET", "/"), 0.5) == "result"
    assert entered.is_set()
    assert cancelled.is_set()
    assert monitor._tasks == []
    assert all(s._task is None or s._task.done() for s in monitor._streams.values())
    assert asyncio.all_tasks() == before


@pytest.mark.parametrize(
    "line",
    [
        "INFO: Shutting down the model now",
        "INFO: Uvicorn running on my laptop",
        "INFO: Started server process for training",
        "INFO: Finished server process [1] with custom output",
        "INFO: Waiting for application input",
        "INFO: Application startup complete with model loaded",
    ],
)
def test_server_like_user_output_is_preserved(line):
    assert _filter_line(line) == line


@pytest.mark.parametrize(
    "line",
    [
        "INFO:     Shutting down",
        "INFO:     Waiting for application shutdown.",
        "INFO:     Application shutdown complete.",
        "INFO:     Finished server process [42]",
        'INFO:     [::1]:1234 - "POST /work HTTP/1.1" 500 Internal Server Error',
    ],
)
def test_exact_server_frames_are_filtered(line):
    assert _filter_line(line) is None


async def test_request_cancellation_stops_monitor(monitored_target):
    target, monitors = monitored_target
    entered = asyncio.Event()

    async def http(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    target._client.http.side_effect = http
    request = asyncio.create_task(target.request("GET", "/"))
    await asyncio.wait_for(entered.wait(), 1)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    monitors[0].stop.assert_awaited_once()
    assert target._requests_in_flight == 0
    assert target._request_monitor is None


async def test_request_elapsed_excludes_monitor_cleanup(monitored_target):
    import time

    target, monitors = monitored_target
    events = Mock()
    target.events = events
    monitor = target._monitor()
    target._monitor = Mock(return_value=monitor)
    cleanup_elapsed = 0

    async def stop():
        nonlocal cleanup_elapsed
        started = time.monotonic()
        await asyncio.sleep(0.05)
        cleanup_elapsed = time.monotonic() - started

    monitor.stop.side_effect = stop
    started = time.monotonic()
    await target.request("GET", "/")
    total = time.monotonic() - started
    reported = events.request_completed.call_args.args[1]
    assert reported < total - cleanup_elapsed


@pytest.mark.parametrize(
    ("status", "followed"),
    [("UNHEALTHY", True), ("THROTTLED", False), ("running", True)],
)
def test_pool_status_controls_logs_not_readiness(monkeypatch, status, followed):
    events = Mock()
    monitor = WorkerMonitor("ep1", "api", events, follow_pool=True)
    attach = Mock()
    monkeypatch.setattr("runpod.apps.monitor.PodLogStream.attach", attach)
    monitor._attach_pool({"workers": [{"id": "w1", "status": status}]})
    assert ("w1" in monitor._streams) is followed
    assert attach.call_count == int(followed)
    events.worker_ready.assert_not_called()


def test_unhealthy_worker_logs_do_not_hide_cold_start(monkeypatch):
    events = Mock()
    monitor = WorkerMonitor("ep1", "api", events, follow_pool=True)
    monkeypatch.setattr("runpod.apps.monitor.PodLogStream.attach", Mock())
    unhealthy = {
        "summary": {"unhealthy": 1},
        "workers": [{"id": "w1", "status": "UNHEALTHY"}],
    }
    monitor._attach_pool({"workers": []})
    monitor._attach_pool(unhealthy)
    monitor._report_counts(unhealthy)
    assert "w1" in monitor._streams
    events.worker_ready.assert_not_called()
    assert events.worker_status.call_args.args[1]["unhealthy"] == 1
    monitor._attach_pool({"workers": [{"id": "w1", "status": "running"}]})
    events.worker_ready.assert_called_once_with("api", "w1")


@pytest.mark.parametrize("during_stop", [False, True])
async def test_empty_pool_then_two_workers_announces_both(monkeypatch, during_stop):
    events = Mock()
    api = SimpleNamespace(endpoint_workers=AsyncMock())
    monitor = WorkerMonitor("ep1", "api", events, api=api, follow_pool=True)
    monkeypatch.setattr("runpod.apps.monitor.PodLogStream.attach", Mock())
    stop = AsyncMock()
    monkeypatch.setattr("runpod.apps.monitor.PodLogStream.stop", stop)
    listing = {
        "workers": [
            {"id": "w1", "status": "running"},
            {"id": "w2", "status": "IDLE"},
        ]
    }
    monitor._attach_pool({"workers": []})
    if during_stop:
        api.endpoint_workers.return_value = listing
        await monitor.stop()
        assert stop.await_count == 2
    else:
        monitor._attach_pool(listing)
    assert [call.args for call in events.worker_ready.call_args_list] == [
        ("api", "w1"),
        ("api", "w2"),
    ]
    monitor._attach_pool(listing)
    assert events.worker_ready.call_count == 2


async def test_unhealthy_worker_output_recovered_during_stop(monkeypatch):
    from datetime import datetime, timedelta, timezone

    events = Mock()
    api = SimpleNamespace(endpoint_workers=AsyncMock())
    api.endpoint_workers.return_value = {
        "workers": [{"id": "w1", "status": "UNHEALTHY"}]
    }
    monitor = WorkerMonitor("ep1", "api", events, api=api, follow_pool=True)
    after = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
    monkeypatch.setattr("runpod.apps.monitor.PodLogStream.attach", Mock())
    monkeypatch.setattr(
        "runpod.apps.logs.pod_logs",
        AsyncMock(return_value={"container": [f"{after} handler stalled"]}),
    )
    await monitor.stop()
    events.worker_log.assert_called_once_with("api", "handler stalled")
    events.worker_ready.assert_not_called()


@pytest.mark.parametrize("initially_cold", [False, True])
def test_serving_worker_flap_does_not_repeat_readiness(monkeypatch, initially_cold):
    events = Mock()
    monitor = WorkerMonitor("ep1", "api", events, follow_pool=True)
    monkeypatch.setattr("runpod.apps.monitor.PodLogStream.attach", Mock())
    if initially_cold:
        monitor._attach_pool({"workers": []})
    for status in ("RUNNING", "THROTTLED", "RUNNING", "UNHEALTHY", "RUNNING"):
        monitor._attach_pool({"workers": [{"id": "w1", "status": status}]})
    assert events.worker_ready.call_count == int(initially_cold)


@pytest.mark.parametrize("cancellations", [1, 2])
async def test_registered_request_cancellation_during_cleanup_lock(
    monitored_target, cancellations
):
    target, monitors = monitored_target
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def http(*args, **kwargs):
        entered.set()
        await finish.wait()
        return {"ok": True}

    target._client.http.side_effect = http
    request = asyncio.create_task(target.request("GET", "/"))
    await asyncio.wait_for(entered.wait(), 1)
    await target._request_monitor_lock.acquire()
    try:
        finish.set()
        await asyncio.sleep(0)
        assert target._requests_in_flight == 1
        for _ in range(cancellations):
            request.cancel()
            await asyncio.sleep(0)
    finally:
        target._request_monitor_lock.release()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert target._requests_in_flight == 0
    assert target._request_monitor is None
    monitors[0].stop.assert_awaited_once()


async def test_cancellation_during_slow_cleanup_preserves_single_monitor(
    monitored_target,
):
    target, monitors = monitored_target
    entered = asyncio.Event()
    finish = asyncio.Event()
    create = target._monitor

    async def stop():
        entered.set()
        await finish.wait()

    def create_monitor(**kwargs):
        monitor = create(**kwargs)
        if len(monitors) == 1:
            monitor.stop.side_effect = stop
        return monitor

    target._monitor = create_monitor
    first = asyncio.create_task(target.request("GET", "/"))
    await asyncio.wait_for(entered.wait(), 1)
    first.cancel()
    second = asyncio.create_task(target.request("GET", "/"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(monitors) == 1
    assert target._request_monitor is monitors[0]
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second == {"ok": True}
    assert len(monitors) == 2
    assert target._requests_in_flight == 0
    assert target._request_monitor is None


async def test_stop_collects_output_from_worker_added_after_last_poll(monkeypatch):
    from datetime import datetime, timedelta, timezone

    events = Mock()
    api = SimpleNamespace(endpoint_workers=AsyncMock())
    api.endpoint_workers.return_value = {
        "workers": [
            {"id": "old", "status": "RUNNING"},
            {"id": "new", "status": "RUNNING"},
        ]
    }
    monitor = WorkerMonitor("ep1", "api", events, api=api, follow_pool=True)
    monkeypatch.setattr("runpod.apps.monitor.PodLogStream.attach", Mock())
    monitor._attach_pool({"workers": [{"id": "old", "status": "RUNNING"}]})
    monitor._streams["old"]._lines_emitted = 1
    after = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
    logs = AsyncMock(return_value={"container": [f"{after} new worker output"]})
    monkeypatch.setattr("runpod.apps.logs.pod_logs", logs)
    await monitor.stop()
    api.endpoint_workers.assert_awaited_once_with("ep1")
    assert set(monitor._streams) == {"old", "new"}
    logs.assert_awaited_once_with("new", log_type="container")
    events.worker_log.assert_called_once_with("api", "new worker output")
    events.worker_ready.assert_not_called()


async def test_failed_final_refresh_still_stops_attached_workers(monkeypatch):
    api = SimpleNamespace(endpoint_workers=AsyncMock(side_effect=RuntimeError("503")))
    monitor = WorkerMonitor("ep1", "api", object(), api=api, follow_pool=True)
    monkeypatch.setattr("runpod.apps.monitor.PodLogStream.attach", Mock())
    stop = AsyncMock()
    monkeypatch.setattr("runpod.apps.monitor.PodLogStream.stop", stop)
    monitor._attach_pool({"workers": [{"id": "old", "status": "RUNNING"}]})
    await monitor.stop()
    api.endpoint_workers.assert_awaited_once_with("ep1")
    stop.assert_awaited_once()


@pytest.mark.parametrize("failure", [False, True])
async def test_slow_snapshot_is_cancelled_with_debug_diagnostic(
    monkeypatch, caplog, failure
):
    import logging
    from datetime import datetime, timedelta, timezone

    events = Mock()
    api = SimpleNamespace(endpoint_workers=AsyncMock())
    api.endpoint_workers.return_value = {
        "workers": [
            {"id": "fast", "status": "RUNNING"},
            {"id": "slow", "status": "UNHEALTHY"},
        ]
    }
    target = LiveTarget("ep1", "api", events=events, api=api)
    monkeypatch.setattr(target._client, "http", AsyncMock(return_value="result"))
    monkeypatch.setattr("runpod.apps.monitor.PodLogStream.attach", Mock())
    monkeypatch.setattr(
        "runpod.apps.targets.REQUEST_MONITOR_STOP_TIMEOUT_SECONDS", 0.01
    )
    after = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
    cancelled = asyncio.Event()

    async def logs(pod_id, **kwargs):
        if pod_id == "slow":
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return {"container": [f"{after} {pod_id} output"]}

    monkeypatch.setattr("runpod.apps.logs.pod_logs", logs)
    caplog.set_level(logging.DEBUG, logger="runpod.apps.targets")
    before = asyncio.all_tasks()
    if failure:
        target._client.http.side_effect = ValueError("request failed")
        with pytest.raises(ValueError, match="request failed"):
            await asyncio.wait_for(target.request("GET", "/"), 0.5)
    else:
        assert await asyncio.wait_for(target.request("GET", "/"), 0.5) == "result"
    assert cancelled.is_set()
    events.worker_log.assert_called_once_with("api", "fast output")
    assert any(
        "worker logs may be incomplete" in message for message in caplog.messages
    )
    assert target._requests_in_flight == 0
    assert target._request_monitor is None
    assert asyncio.all_tasks() == before


async def test_dispatch_and_elapsed_exclude_previous_request_cleanup(monitored_target):
    import time

    target, monitors = monitored_target
    target.events = Mock()
    entered = asyncio.Event()
    release = asyncio.Event()
    create = target._monitor

    async def stop():
        entered.set()
        await release.wait()

    def create_monitor(**kwargs):
        monitor = create(**kwargs)
        if len(monitors) == 1:
            monitor.stop.side_effect = stop
        return monitor

    target._monitor = create_monitor
    first = asyncio.create_task(target.request("GET", "/first"))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(target.request("GET", "/second"))
    started_waiting = time.monotonic()
    try:
        await asyncio.sleep(0.05)
        waited = time.monotonic() - started_waiting
        assert target.events.dispatch.call_count == 1
    finally:
        release.set()
        await asyncio.gather(first, second)
    assert [call.args[1] for call in target.events.dispatch.call_args_list] == [
        "GET /first",
        "GET /second",
    ]
    elapsed = target.events.request_completed.call_args.args[1]
    assert elapsed < waited
