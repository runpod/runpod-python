"""resource specifications produced by app decorators.

a ResourceSpec is the declarative description of one deployable resource.
it is what the manifest serializes, what `rp flash deploy` ships to the backend,
and what dev-session provisioning consumes. it holds no live state.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from functools import cache
from typing import Any

from .datacenter import CPU5_DATACENTERS, DEFAULT_DATACENTERS, DataCenter, datacenter_id
from .errors import InvalidResourceError
from .gpu import GpuGroup, GpuLike, GpuType
from .volume import Volume, normalize_mounts, validate_mounts

log = logging.getLogger(__name__)

DEFAULT_WORKERS: tuple[int, int] = (0, 3)

DATACENTER_IDS_DOCS_URL = (
    "https://docs.runpod.io/api-reference-v2/catalog/list-data-centers"
)

SCALER_TYPES = frozenset({"QUEUE_DELAY", "REQUEST_COUNT"})
DEFAULT_SCALER_VALUE = 4

# cuda versions the platform can filter hosts by
CUDA_VERSIONS = frozenset(
    {
        "11.8",
        "12.0",
        "12.1",
        "12.2",
        "12.3",
        "12.4",
        "12.5",
        "12.6",
        "12.7",
        "12.8",
        "12.9",
        "13.0",
    }
)


class ResourceKind(str, Enum):
    QUEUE = "queue"
    """queue-based serverless endpoint."""

    API = "api"
    """load-balanced serverless endpoint with http routes."""

    TASK = "task"
    """ephemeral pod compute, provisioned per call."""


@dataclass(frozen=True)
class RouteSpec:
    """one http route on an api resource."""

    method: str
    path: str
    handler_name: str


def normalize_workers(workers: int | tuple[int, int] | None) -> tuple[int, int]:
    """int n -> (0, n); (min, max) passes through; None -> default."""
    if workers is None:
        return DEFAULT_WORKERS
    if isinstance(workers, int):
        parsed = (DEFAULT_WORKERS[0], workers)
    elif isinstance(workers, (tuple, list)) and len(workers) == 2:
        parsed = (int(workers[0]), int(workers[1]))
    else:
        raise InvalidResourceError(
            f"workers must be an int or (min, max) tuple, got {workers!r}"
        )
    min_w, max_w = parsed
    if min_w < 0 or max_w < 1:
        raise InvalidResourceError(f"invalid worker range ({min_w}, {max_w})")
    if min_w > max_w:
        raise InvalidResourceError(f"workers min ({min_w}) cannot exceed max ({max_w})")
    return (min_w, max_w)


def normalize_gpu(
    gpu: GpuGroup | GpuType | str | list[GpuGroup | GpuType | str] | None,
) -> list[str] | None:
    """normalize gpu input to a list of api-facing string values."""
    if gpu is None:
        return None
    if not isinstance(gpu, list):
        gpu = [gpu]
    from .gpu import resolve_gpu_string

    out: list[str] = []
    for g in gpu:
        if isinstance(g, (GpuGroup, GpuType)):
            out.append(g.value)
        elif isinstance(g, str):
            # strings resolve strictly: pool ids and device names pass
            # through, shorthands ("4090", "B200") expand, and typos
            # fail at decoration time instead of at the api
            out.extend(resolve_gpu_string(g))
        else:
            raise InvalidResourceError(
                f"gpu must be a GpuGroup, GpuType, or string, got {type(g).__name__}"
            )
    return out


def normalize_cpu(
    cpu: str | list[str] | None,
) -> list[str] | None:
    """normalize cpu instance ids to a list of strings."""
    if cpu is None:
        return None
    if isinstance(cpu, str):
        cpu = [cpu]
    if not isinstance(cpu, list):
        raise InvalidResourceError(
            f"cpu must be an instance id string or list, got {type(cpu).__name__}"
        )
    if not cpu or any(not isinstance(c, str) or not c.strip() for c in cpu):
        raise InvalidResourceError("cpu must contain non-empty instance ids")
    from ..api.ctl_commands import _cpu_config

    for instance_id in cpu:
        try:
            _cpu_config(instance_id)
        except ValueError as exc:
            raise InvalidResourceError(f"unknown cpu {instance_id!r}. {exc}") from exc
    return list(cpu)


def normalize_scaler_type(scaler_type: str | None) -> str | None:
    """validate a scaler type string, tolerating lowercase."""
    if scaler_type is None:
        return None
    normalized = str(scaler_type).strip().upper()
    if normalized not in SCALER_TYPES:
        raise InvalidResourceError(
            f"scaler_type must be one of {sorted(SCALER_TYPES)}, got {scaler_type!r}"
        )
    return normalized


def normalize_cuda_version(version: str | None) -> str | None:
    """validate a minimum cuda version string."""
    if version is None:
        return None
    normalized = str(version).strip()
    if normalized not in CUDA_VERSIONS:
        raise InvalidResourceError(
            f"min_cuda_version must be one of "
            f"{', '.join(sorted(CUDA_VERSIONS))}, got {version!r}"
        )
    return normalized


@cache
def _warn_unlisted_datacenter(dc_id: str) -> None:
    # specs revalidate many times per deploy; warn once per id per process
    log.warning(
        "%r doesn't look like a valid datacenter id (see %s) but will be used anyway",
        dc_id,
        DATACENTER_IDS_DOCS_URL,
    )


def normalize_datacenter(
    datacenter: str | list[str] | None,
) -> list[str] | None:
    """normalize enum values and string variants to api datacenter ids.

    ids outside the built-in DataCenter list pass through with a warning;
    blank or non-string values raise InvalidResourceError.
    """
    if datacenter is None:
        return None
    values = [datacenter] if isinstance(datacenter, str) else datacenter
    try:
        ids = [datacenter_id(value) for value in values]
    except (AttributeError, TypeError) as exc:
        raise InvalidResourceError(f"invalid datacenter: {datacenter!r}") from exc
    if not all(ids):
        raise InvalidResourceError(f"invalid datacenter: {datacenter!r}")
    for dc_id in ids:
        if not DataCenter.is_known(dc_id):
            _warn_unlisted_datacenter(dc_id)
    return ids


@dataclass
class ResourceSpec:
    """declarative config for one app resource."""

    kind: ResourceKind
    name: str
    gpu: GpuLike | list[GpuLike] | None = None
    cpu: str | list[str] | None = None
    gpu_count: int = 1
    workers: int | tuple[int, int] | None = DEFAULT_WORKERS
    idle_timeout: int = 60
    dependencies: list[str] | None = None
    system_dependencies: list[str] | None = None
    mounts: Mapping[str, Volume] | None = None
    env: dict[str, Any] | None = None
    datacenter: str | list[str] | None = None
    image: str | None = None
    registry_auth: str | None = None
    model: Any | None = None
    schedule: str | None = None
    max_concurrency: int = 1
    execution_timeout_ms: int = 0
    flashboot: bool = True
    scaler_type: str | None = None
    scaler_value: int = DEFAULT_SCALER_VALUE
    min_cuda_version: str | None = None
    accelerate_downloads: bool = True
    container_disk_gb: int | None = None
    routes: list[RouteSpec] = field(default_factory=list)
    asgi_factory: str | None = None
    image_only: bool = False
    docker_args: str | None = None

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """normalize and validate mutable configuration before it is consumed."""
        try:
            self.kind = ResourceKind(self.kind)
        except ValueError as exc:
            raise InvalidResourceError(f"invalid resource kind: {self.kind!r}") from exc
        self.gpu = normalize_gpu(self.gpu)
        self.cpu = normalize_cpu(self.cpu)
        self.workers = normalize_workers(self.workers)
        self.scaler_type = normalize_scaler_type(self.scaler_type)
        self.min_cuda_version = normalize_cuda_version(self.min_cuda_version)
        self.datacenter = normalize_datacenter(self.datacenter)
        self.mounts = normalize_mounts(self.mounts)
        if self.gpu is not None and self.cpu is not None:
            raise InvalidResourceError(
                f"resource '{self.name}': gpu and cpu are mutually exclusive"
            )
        if (
            self.cpu
            and all(instance.startswith("cpu5") for instance in self.cpu)
            and self.datacenter
            and all(dc in DEFAULT_DATACENTERS for dc in self.datacenter)
            and not any(dc in CPU5_DATACENTERS for dc in self.datacenter)
        ):
            supported = ", ".join(dc.value for dc in CPU5_DATACENTERS)
            raise InvalidResourceError(
                f"resource '{self.name}': cpu5 instances in the default datacenter "
                "pool are only available in "
                f"{supported}, but datacenter is pinned to {', '.join(self.datacenter)}. "
                f"include a supported datacenter or remove the datacenter pin"
            )
        validate_mounts(self.mounts, self.kind.value, self.is_cpu)
        if not isinstance(self.name, str) or not self.name:
            raise InvalidResourceError("resource name must be a non-empty string")
        if self.gpu_count < 1:
            raise InvalidResourceError(
                f"resource '{self.name}': gpu_count must be >= 1"
            )
        if (
            isinstance(self.idle_timeout, bool)
            or not isinstance(self.idle_timeout, int)
            or not 1 <= self.idle_timeout <= 3600
        ):
            raise InvalidResourceError(
                f"'{self.name}': idle_timeout must be a whole number from 1 to 3600 seconds"
            )
        if self.max_concurrency < 1:
            raise InvalidResourceError(
                f"resource '{self.name}': max_concurrency must be >= 1, "
                f"got {self.max_concurrency}"
            )
        if self.execution_timeout_ms < 0:
            raise InvalidResourceError(
                f"resource '{self.name}': execution_timeout_ms must be >= 0"
            )
        if self.scaler_value < 1:
            raise InvalidResourceError(
                f"resource '{self.name}': scaler_value must be >= 1"
            )
        if self.container_disk_gb is not None and self.container_disk_gb < 1:
            raise InvalidResourceError(
                f"resource '{self.name}': container_disk_gb must be >= 1"
            )
        if self.min_cuda_version is not None and self.is_cpu:
            raise InvalidResourceError(
                f"resource '{self.name}': min_cuda_version has no effect "
                f"on cpu resources"
            )
        if self.model is not None and self.kind is ResourceKind.TASK:
            raise InvalidResourceError(
                f"resource '{self.name}': platform-cached models are only "
                f"available on queue and api resources; tasks download "
                f"weights themselves"
            )
        self._validate_image_only()
        if self.schedule is not None and (
            not isinstance(self.schedule, str) or not self.schedule
        ):
            raise InvalidResourceError("cron must be a non-empty string")
        from .markers import validate_route

        seen = set()
        for route in self.routes:
            if not isinstance(route, RouteSpec):
                raise InvalidResourceError("routes must contain RouteSpec values")
            try:
                validate_route(route.method, route.path)
            except ValueError as exc:
                raise InvalidResourceError(str(exc)) from exc
            key = (route.method, route.path)
            if key in seen:
                raise InvalidResourceError(
                    f"duplicate route {route.method} {route.path} on {self.name}"
                )
            seen.add(key)

    def _validate_image_only(self) -> None:
        """image-only resources run a prebuilt worker image's own handler."""
        if not self.image_only:
            if self.docker_args is not None:
                raise InvalidResourceError(
                    f"resource '{self.name}': args are only supported on "
                    f"image queues (Queue(image=...))"
                )
            return
        if self.kind is not ResourceKind.QUEUE:
            raise InvalidResourceError(
                f"resource '{self.name}': image-only resources are queue endpoints"
            )
        if not isinstance(self.image, str) or not self.image.strip():
            raise InvalidResourceError(
                f"resource '{self.name}': Queue(image=...) needs a non-empty image"
            )
        if self.docker_args is not None and not isinstance(self.docker_args, str):
            raise InvalidResourceError(
                f"resource '{self.name}': args must be a string start command"
            )

    @property
    def is_cpu(self) -> bool:
        return self.cpu is not None

    @property
    def effective_min_cuda_version(self) -> str | None:
        if self.is_cpu:
            return None
        return self.min_cuda_version or "12.8"

    @property
    def effective_scaler_type(self) -> str:
        """the scaler the endpoint deploys with: explicit or kind default."""
        if self.scaler_type:
            return self.scaler_type
        return "REQUEST_COUNT" if self.kind is ResourceKind.API else "QUEUE_DELAY"

    def to_manifest(self, *, include_env: bool = True) -> dict[str, Any]:
        """serialize for the deploy manifest.

        include_env is False for endpoints, whose env reaches workers
        through the endpoint template rather than the manifest, so it is
        never written into the packaged artifact.
        """
        self.validate()
        data: dict[str, Any] = {
            "kind": self.kind.value,
            "name": self.name,
            "gpuCount": self.gpu_count,
            "workersMin": self.workers[0],
            "workersMax": self.workers[1],
            "idleTimeout": self.idle_timeout,
        }
        if self.gpu is not None:
            data["gpus"] = self.gpu
        if self.cpu is not None:
            data["instanceIds"] = self.cpu
        if self.dependencies:
            data["dependencies"] = self.dependencies
        if self.system_dependencies:
            data["systemDependencies"] = self.system_dependencies
        if self.mounts:
            data["mounts"] = [
                {"kind": volume.kind, "reference": volume.reference, "path": path}
                for path, volume in self.mounts.items()
            ]
        if self.env and include_env:
            from .secret import render_env

            data["env"] = render_env(self.env)
        if self.datacenter:
            data["locations"] = ",".join(self.datacenter)
        if self.image:
            data["imageName"] = self.image
        if self.registry_auth:
            data["registryAuth"] = self.registry_auth
        if self.model:
            from .model import model_reference

            data["model"] = model_reference(self.model)
        if self.schedule:
            data["schedule"] = self.schedule
        if self.max_concurrency != 1:
            data["maxConcurrency"] = self.max_concurrency
        if self.execution_timeout_ms:
            data["executionTimeoutMs"] = self.execution_timeout_ms
        if not self.flashboot:
            data["flashboot"] = False
        if self.scaler_type:
            data["scalerType"] = self.scaler_type
        if self.scaler_value != DEFAULT_SCALER_VALUE:
            data["scalerValue"] = self.scaler_value
        if min_cuda_version := self.effective_min_cuda_version:
            data["minCudaVersion"] = min_cuda_version
        if not self.accelerate_downloads:
            data["accelerateDownloads"] = False
        if self.container_disk_gb:
            data["containerDiskGb"] = self.container_disk_gb
        if self.routes:
            data["routes"] = [
                {"method": r.method, "path": r.path, "handler": r.handler_name}
                for r in self.routes
            ]
        if self.asgi_factory:
            data["asgiFactory"] = self.asgi_factory
        # docker_args is left out: every endpoint in the environment receives
        # this manifest, so a credential in one image's start command would
        # reach its siblings. the owning endpoint gets it through its template.
        if self.image_only:
            data["imageOnly"] = True
        return data
