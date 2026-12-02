"""interruption cleanup for synchronous spawned task jobs."""

import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX SIGINT delivery")
@pytest.mark.parametrize("deployed", [False, True])
def test_sync_wait_interrupt_finishes_pod_deletion(deployed):
    script = """
import asyncio
import os
import signal
import sys
import threading
from unittest.mock import AsyncMock, MagicMock

from runpod.apps.spec import ResourceKind, ResourceSpec
from runpod.apps.tasks import DeployedTaskExecution, TaskExecution, TaskJob

polling = threading.Event()
deleted = threading.Event()

async def poll():
    polling.set()
    await asyncio.Future()

async def delete(*args):
    await asyncio.sleep(0.1)
    deleted.set()

deletion = AsyncMock(side_effect=delete)
if DEPLOYED:
    execution = DeployedTaskExecution(
        "demo", "prod", "work", api=MagicMock(terminate=deletion)
    )
else:
    execution = TaskExecution(
        ResourceSpec(kind=ResourceKind.TASK, name="work", cpu=["cpu3c-1-2"]),
        api=MagicMock(terminate_pod=deletion),
    )
execution.pod_id = "pod-9"
execution.poll_result = poll
job = TaskJob(execution)

def interrupt():
    if not polling.wait(5):
        print("task did not start polling within 5 seconds", file=sys.stderr, flush=True)
        os._exit(2)
    os.kill(os.getpid(), signal.SIGINT)

threading.Thread(target=interrupt, daemon=True).start()
try:
    job.wait()
except KeyboardInterrupt:
    assert deleted.is_set()
else:
    raise AssertionError("interruption was swallowed")

assert job.pod_id == "pod-9"
if DEPLOYED:
    deletion.assert_awaited_once_with("pod-9", execution.token)
else:
    deletion.assert_awaited_once_with("pod-9")
job.cancel()
deletion.assert_awaited_once()
"""
    result = subprocess.run(
        [sys.executable, "-c", f"DEPLOYED = {deployed!r}\n" + script],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
