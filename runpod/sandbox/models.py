"""Typed snapshots and results returned by the sandbox domain."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Mapping, Optional

from runpod.error import QueryError, RunPodError

SandboxState = Literal["CREATING", "RUNNING", "TERMINATED", "FAILED"]
LogSource = Literal["container", "system"]


def _timestamp(value: str) -> datetime:
    value = re.sub(
        r"(T\d{2}:\d{2}:\d{2}\.)(\d+)",
        lambda match: match[1] + match[2][:6].ljust(6, "0"),
        value,
    )
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass(frozen=True)
class SandboxCompute:
    vcpu_count: float
    memory_in_gb: float
    container_disk_in_gb: int
    cost_per_hr: float


@dataclass(frozen=True)
class SandboxInfo:
    """A server snapshot. Reading fields does not fetch or refresh anything."""

    id: str
    name: str
    state: SandboxState
    idle_timeout_seconds: int
    max_lifetime_seconds: int
    last_activity_at: datetime
    idle_expires_at: datetime
    expires_at: datetime
    created_at: datetime
    updated_at: datetime
    template_id: Optional[str]
    image: Optional[str]
    cpu_flavor_id: Optional[str]
    termination_reason: Optional[str]
    terminated_at: Optional[datetime]
    labels: Optional[Mapping[str, str]]
    compute: Optional[SandboxCompute]
    data_center_id: Optional[str]
    env: Optional[Mapping[str, str]]
    registry: Optional[str]
    started_at: Optional[datetime]
    ssh: Optional[Mapping[str, Any]]
    ports: Optional[list[Mapping[str, Any]]]
    mounts: Optional[Mapping[str, list[Mapping[str, str]]]]
    cmd: Optional[list[str]]
    entrypoint: Optional[list[str]]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SandboxInfo":
        compute = data.get("compute")
        terminated_at = data.get("terminatedAt")
        started_at = data.get("startedAt")
        return cls(
            id=data["id"],
            name=data["name"],
            state=data["state"],
            idle_timeout_seconds=data["idleTimeoutSeconds"],
            max_lifetime_seconds=data["maxLifetimeSeconds"],
            last_activity_at=_timestamp(data["lastActivityAt"]),
            idle_expires_at=_timestamp(data["idleExpiresAt"]),
            expires_at=_timestamp(data["expiresAt"]),
            created_at=_timestamp(data["createdAt"]),
            updated_at=_timestamp(data["updatedAt"]),
            template_id=data.get("templateId"),
            image=data.get("image"),
            cpu_flavor_id=(data.get("cpu") or {}).get("id"),
            termination_reason=data.get("terminationReason"),
            terminated_at=_timestamp(terminated_at) if terminated_at else None,
            labels=dict(data["labels"]) if data.get("labels") is not None else None,
            data_center_id=data.get("dataCenterId"),
            env=dict(data["env"]) if data.get("env") is not None else None,
            registry=data.get("registry"),
            started_at=_timestamp(started_at) if started_at is not None else None,
            ssh=dict(data["ssh"]) if data.get("ssh") is not None else None,
            ports=(
                [dict(port) for port in data["ports"]]
                if data.get("ports") is not None
                else None
            ),
            mounts=(
                {
                    kind: [dict(mount) for mount in mounts]
                    for kind, mounts in data["mounts"].items()
                }
                if data.get("mounts") is not None
                else None
            ),
            cmd=list(data["cmd"]) if data.get("cmd") is not None else None,
            entrypoint=(
                list(data["entrypoint"]) if data.get("entrypoint") is not None else None
            ),
            compute=(
                SandboxCompute(
                    vcpu_count=compute["vcpuCount"],
                    memory_in_gb=compute["memoryInGb"],
                    container_disk_in_gb=compute["containerDiskInGb"],
                    cost_per_hr=compute["costPerHr"],
                )
                if compute is not None
                else None
            ),
        )


@dataclass(frozen=True)
class ExecResult:
    """command output with nullable host-reported execution details."""

    output: str
    error: Optional[str] = None
    stdout: Optional[str] = None
    stderr: Optional[str] = None
    exit_code: Optional[int] = None
    duration_ms: Optional[int] = None
    truncated: Optional[bool] = None
    timed_out: bool | None = None

    @classmethod
    def from_file_api(cls, data: Mapping[str, Any]) -> "ExecResult":
        if not (
            isinstance(data, dict)
            and isinstance(data.get("stdout"), str)
            and isinstance(data.get("stderr"), str)
            and isinstance(data.get("timed_out"), bool)
            and isinstance(data.get("truncated"), bool)
            and type(data.get("duration_ms")) is int
            and "exit_code" in data
            and (
                data["exit_code"] is None
                if data["timed_out"]
                else type(data["exit_code"]) is int
            )
        ):
            raise QueryError("Invalid sandbox execution result", "POST /exec")
        error = None
        if data["timed_out"]:
            error = "Sandbox command timed out"
        elif data["exit_code"] != 0:
            error = f"Sandbox command exited with status {data['exit_code']}"
        return cls(
            output=data["stdout"] + data["stderr"],
            error=error,
            stdout=data["stdout"],
            stderr=data["stderr"],
            exit_code=data["exit_code"],
            timed_out=data["timed_out"],
            truncated=data["truncated"],
            duration_ms=data["duration_ms"],
        )


@dataclass(frozen=True)
class LogEvent:
    """One log record; preserve the opaque SSE id for subsequent resume requests."""

    source: LogSource
    line: str
    timestamp: datetime
    id: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "LogEvent":
        return cls(
            source=data["source"],
            line=data["line"],
            timestamp=_timestamp(data["ts"]),
            id=data.get("id"),
        )


class SandboxExecutionError(RunPodError):
    """A command failed with check=True; its partial output remains available."""

    def __init__(self, sandbox_id: str, result: ExecResult):
        super().__init__(
            result.error or f"Sandbox command exited with status {result.exit_code}"
        )
        self.sandbox_id = sandbox_id
        self.result = result


class SandboxStateError(RunPodError):
    """An operation cannot proceed because the sandbox reached a terminal state."""

    def __init__(self, info: SandboxInfo):
        super().__init__(
            f"Sandbox {info.id} is {info.state}"
            + (f": {info.termination_reason}" if info.termination_reason else "")
        )
        self.info = info


class SandboxStartupTimeout(TimeoutError):
    """The sandbox did not accept the operation within the startup deadline."""

    def __init__(self, sandbox_id: str, timeout: float):
        super().__init__(
            f"Sandbox {sandbox_id} did not become ready within {timeout:g}s"
        )
        self.sandbox_id = sandbox_id
        self.timeout = timeout
