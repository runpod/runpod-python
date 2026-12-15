"""Sync and async sandbox lifecycles, execution results, and log streams.

Run a command on a local file and bring back its result::

    with Sandbox(image="python:3.12-slim", cmd=["sleep", "infinity"]) as sandbox:
        sandbox.upload_file("input.txt", "/tmp/input.txt")
        sandbox.exec(["gzip", "input.txt"], work_dir="/tmp", check=True)
        sandbox.download_file("/tmp/input.txt.gz", "result.gz")

        sandbox.upload_file(b"hello", "/tmp/message")
        message = sandbox.download_file("/tmp/message")
        with open("data.bin", "rb") as source:
            sandbox.upload_file(source, "/tmp/data.bin")

AsyncioSandbox supports the same operations with async with and await.
Foreground commands and file transfers connect to the sandbox proxy with
the private sandbox_token returned at creation. To reconnect, pass it to
Sandbox.get(sandbox_id, sandbox_token=token). Keep it out of logs. Without
the token, handles can run REST commands but cannot transfer files.
"""

from runpod.api.sandboxes import SandboxCreationError

from .asyncio import AsyncioSandbox, AsyncioSandboxLogStream
from .models import (
    ExecResult,
    LogEvent,
    LogSource,
    SandboxCompute,
    SandboxExecutionError,
    SandboxInfo,
    SandboxStartupTimeout,
    SandboxState,
    SandboxStateError,
)
from .sync import Sandbox, SandboxLogs

__all__ = [
    "AsyncioSandbox",
    "AsyncioSandboxLogStream",
    "Sandbox",
    "SandboxLogs",
    "ExecResult",
    "LogEvent",
    "LogSource",
    "SandboxCompute",
    "SandboxExecutionError",
    "SandboxCreationError",
    "SandboxInfo",
    "SandboxStartupTimeout",
    "SandboxState",
    "SandboxStateError",
]
