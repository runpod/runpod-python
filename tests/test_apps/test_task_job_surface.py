"""sync and async operations on spawned task jobs."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from runpod.apps import App
from runpod.apps.app import _clear_registry
from runpod.apps.spec import ResourceKind, ResourceSpec
from runpod.apps.targets import PodTarget
from runpod.apps.tasks import DeployedTaskExecution, TaskExecution, TaskJob
from runpod.error import QueryError


@pytest.fixture(autouse=True)
def clean_registry():
    _clear_registry()
    yield
    _clear_registry()


@pytest.fixture(params=["local", "deployed"])
def execution(request):
    api = MagicMock()
    if request.param == "local":
        api.terminate_pod = AsyncMock()
        execution = TaskExecution(
            ResourceSpec(kind=ResourceKind.TASK, name="work", cpu=["cpu3c-1-2"]),
            api=api,
        )
    else:
        api.terminate = AsyncMock()
        execution = DeployedTaskExecution("demo", "prod", "work", api=api)
    execution.pod_id = "pod-9"
    execution.poll_result = AsyncMock(
        return_value={"success": True, "json_result": {"answer": 42}}
    )
    execution.set_timeout = AsyncMock()
    return execution


def deletion(execution):
    if isinstance(execution, DeployedTaskExecution):
        return execution.api.terminate
    return execution.api.terminate_pod


def test_wait_sync_returns_cached_result_and_retains_pod_id(execution):
    job = TaskJob(execution)

    assert job.wait(timeout=60) == {"answer": 42}
    assert job.wait() == {"answer": 42}
    assert job.pod_id == "pod-9"
    assert execution.pod_id == "pod-9"
    execution.poll_result.assert_awaited_once()
    execution.set_timeout.assert_awaited_once_with(60)
    deletion(execution).assert_awaited_once()


async def test_wait_async_returns_cached_result_and_retains_pod_id(execution):
    job = TaskJob(execution)

    assert await job.wait.aio(timeout=60) == {"answer": 42}
    assert await job.wait.aio() == {"answer": 42}
    assert job.pod_id == "pod-9"
    execution.poll_result.assert_awaited_once()
    execution.set_timeout.assert_awaited_once_with(60)
    deletion(execution).assert_awaited_once()


def test_cancel_sync_retains_pod_id_and_is_idempotent(execution):
    job = TaskJob(execution)

    assert job.cancel() is None
    assert job.cancel() is None
    assert job.pod_id == "pod-9"
    execution.poll_result.assert_not_awaited()
    deletion(execution).assert_awaited_once()


async def test_cancel_async_retains_pod_id_and_is_idempotent(execution):
    job = TaskJob(execution)

    assert await job.cancel.aio() is None
    assert await job.cancel.aio() is None
    assert job.pod_id == "pod-9"
    execution.poll_result.assert_not_awaited()
    deletion(execution).assert_awaited_once()


async def test_sync_wait_inside_running_loop_uses_bridge(execution):
    caller_loop = asyncio.get_running_loop()
    loops = []

    async def poll():
        loops.append(asyncio.get_running_loop())
        return {"success": True, "json_result": 42}

    execution.poll_result = poll
    assert TaskJob(execution).wait() == 42
    assert loops[0] is not caller_loop
    deletion(execution).assert_awaited_once()


@pytest.mark.parametrize(
    "failure", [RuntimeError("poll failed"), asyncio.CancelledError()]
)
async def test_failed_wait_retains_pod_id_after_cleanup(execution, failure):
    job = TaskJob(execution)
    execution.poll_result.side_effect = failure

    with pytest.raises(type(failure)):
        await job.wait.aio()

    assert job.pod_id == "pod-9"
    await job.cancel.aio()
    deletion(execution).assert_awaited_once()


def test_sync_wait_propagates_failure_after_cleanup(execution):
    job = TaskJob(execution)
    failure = RuntimeError("poll failed")
    execution.poll_result.side_effect = failure

    with pytest.raises(RuntimeError) as caught:
        job.wait()

    assert caught.value is failure
    assert job.pod_id == "pod-9"
    deletion(execution).assert_awaited_once()


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_wait_timeout_retains_pod_id_after_cleanup(execution, asynchronous):
    job = TaskJob(execution)

    with pytest.raises(TimeoutError, match="pod-9"):
        if asynchronous:
            await job.wait.aio(timeout=0)
        else:
            job.wait(timeout=0)

    assert job.pod_id == "pod-9"
    execution.set_timeout.assert_awaited_once_with(0)
    execution.poll_result.assert_not_awaited()
    deletion(execution).assert_awaited_once()


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_failed_termination_can_be_retried(execution, asynchronous):
    delete = deletion(execution)
    delete.side_effect = [RuntimeError("delete failed"), None]
    job = TaskJob(execution)

    with pytest.raises(RuntimeError, match="delete failed"):
        if asynchronous:
            await job.cancel.aio()
        else:
            job.cancel()
    assert job.pod_id == "pod-9"
    assert not job._done

    if asynchronous:
        await job.cancel.aio()
        await job.cancel.aio()
    else:
        job.cancel()
        job.cancel()
    assert job.pod_id == "pod-9"
    assert delete.await_count == 2


async def test_already_deleted_pod_retains_id_without_repeated_requests(execution):
    delete = deletion(execution)
    delete.side_effect = QueryError("not found", status_code=404)

    await execution.terminate()
    await execution.terminate()

    assert execution.pod_id == "pod-9"
    delete.assert_awaited_once()


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_spawn_and_wait_use_matching_surfaces(monkeypatch, asynchronous):
    app = App("task-job-surface")

    @app.task(cpu="cpu3c-1-2")
    def work():
        return 42

    api = MagicMock(
        deploy_task_pod=AsyncMock(return_value={"id": "spawned-pod"}),
        terminate_pod=AsyncMock(),
    )
    execution = TaskExecution(work.spec, api=api)
    execution.wait_ready = AsyncMock()
    execution.submit = AsyncMock()
    execution.poll_result = AsyncMock(return_value={"success": True, "json_result": 42})
    monkeypatch.setattr("runpod.apps.tasks.TaskExecution", lambda *a, **kw: execution)
    monkeypatch.setattr(
        app, "_resolve", AsyncMock(return_value=PodTarget(work.spec, work._fn))
    )

    if asynchronous:
        job = await work.spawn.aio()
        result = await job.wait.aio()
    else:
        job = work.spawn()
        result = job.wait()

    assert result == 42
    assert job.pod_id == "spawned-pod"
    api.deploy_task_pod.assert_awaited_once()
    api.terminate_pod.assert_awaited_once_with("spawned-pod")
