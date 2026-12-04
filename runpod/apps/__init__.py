"""app-centric sdk surface: App, decorated handles, and execution primitives."""

from .app import App, get_registered_apps
from .context import Context, current_context, is_local
from .datacenter import DataCenter
from .entrypoint import local_entrypoint
from .errors import (
    AppError,
    AppHTTPError,
    EndpointNotFound,
    JobNotFound,
    JobStatusError,
    RemoteExecutionError,
    ScheduleNotSupported,
)
from .handles import ApiHandle, FunctionHandle, WorkerImageHandle
from .job import Job
from .markers import delete, get, init, patch, post, put
from .model import Model
from .secret import Secret
from .spec import ResourceKind, ResourceSpec, RouteSpec
from .stubs import Api, Queue, Task
from .volume import GlobalVolume, NetworkVolume, Volume

__all__ = [
    "Api",
    "ApiHandle",
    "App",
    "AppError",
    "AppHTTPError",
    "Context",
    "DataCenter",
    "EndpointNotFound",
    "FunctionHandle",
    "GlobalVolume",
    "Job",
    "JobNotFound",
    "JobStatusError",
    "Model",
    "NetworkVolume",
    "Queue",
    "Task",
    "Secret",
    "Volume",
    "RemoteExecutionError",
    "ResourceKind",
    "ResourceSpec",
    "RouteSpec",
    "WorkerImageHandle",
    "ScheduleNotSupported",
    "current_context",
    "delete",
    "get",
    "get_registered_apps",
    "init",
    "is_local",
    "local_entrypoint",
    "patch",
    "post",
    "put",
]


def __getattr__(name):
    if name == "schedule":
        raise AttributeError(
            "recurring schedules are not supported by the runpod api. "
            "use an external scheduler to invoke a deployed queue function with .spawn()."
        )
    raise AttributeError(f"module 'runpod.apps' has no attribute {name!r}")
