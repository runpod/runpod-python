"""the App registry: where a project declares its resources.

    import runpod
    from runpod import App, GpuType

    app = App("my-app")

    @app.queue(name="transcribe", gpu=GpuType.NVIDIA_GEFORCE_RTX_4090)
    async def transcribe(audio_url: str): ...

`rp flash deploy` imports project modules, collects App instances from the
module-level registry, and ships each app's resources. resolution of
deployed resources is fully server-side (sentinel headers), so apps hold
no persistent local state.
"""

import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .context import Context, current_context
from .errors import EndpointNotFound, InvalidResourceError
from .gpu import GpuLike
from .handles import ApiHandle, FunctionHandle, WorkerImageHandle
from .spec import (
    DEFAULT_SCALER_VALUE,
    ResourceKind,
    ResourceSpec,
)
from .targets import InvocationTarget, PodTarget, SentinelTarget
from .volume import Volume

Handle = FunctionHandle | ApiHandle | WorkerImageHandle

DEFAULT_ENV = "default"

_REGISTRY: list["App"] = []


def get_registered_apps() -> list["App"]:
    """all App instances created in this process."""
    return list(_REGISTRY)


def _clear_registry() -> None:
    """testing only."""
    _REGISTRY.clear()


def _restore_registry(apps: list["App"]) -> None:
    """restore the registry from a discovery snapshot."""
    _REGISTRY[:] = apps


class App:
    """a named collection of deployable resources."""

    def __init__(self, name: str, *, env: str = DEFAULT_ENV):
        if not name or not isinstance(name, str):
            raise InvalidResourceError("App name must be a non-empty string")
        self.name = name
        self.env = env
        self._source_file = Path(sys._getframe(1).f_code.co_filename).resolve()
        self._resources: dict[str, Handle] = {}
        self._dev_events: object | None = None
        self._dev_targets: dict[str, InvocationTarget] = {}
        _REGISTRY.append(self)

    @property
    def resources(self) -> dict[str, Handle]:
        return dict(self._resources)

    def _register(self, name: str, handle: Handle) -> None:
        if name in self._resources:
            raise InvalidResourceError(
                f"duplicate resource name '{name}' in app '{self.name}'"
            )
        self._resources[name] = handle

    def queue(
        self,
        *,
        name: str | None = None,
        gpu: GpuLike | list[GpuLike] | None = None,
        cpu: str | list[str] | None = None,
        gpu_count: int = 1,
        workers: int | tuple[int, int] | None = None,
        idle_timeout: int = 60,
        dependencies: list[str] | None = None,
        system_dependencies: list[str] | None = None,
        mounts: Mapping[str, Volume] | None = None,
        env: dict[str, Any] | None = None,
        datacenter: str | list[str] | None = None,
        image: str | None = None,
        registry_auth: str | None = None,
        model: Any | None = None,
        max_concurrency: int = 1,
        execution_timeout_ms: int = 0,
        flashboot: bool = True,
        scaler_type: str | None = None,
        scaler_value: int = DEFAULT_SCALER_VALUE,
        min_cuda_version: str | None = None,
        accelerate_downloads: bool = True,
        container_disk_gb: int | None = None,
    ) -> Callable[[Callable], FunctionHandle]:
        """declare a queue-based serverless endpoint from a function.

        gpu resources default to min_cuda_version="12.8", including custom
        images. set an explicit version to select a different host cuda floor.
        """

        def decorator(fn: Callable) -> FunctionHandle:
            spec = ResourceSpec(
                kind=ResourceKind.QUEUE,
                name=name or fn.__name__,
                gpu=gpu,
                cpu=cpu,
                gpu_count=gpu_count,
                workers=workers,
                idle_timeout=idle_timeout,
                dependencies=dependencies,
                system_dependencies=system_dependencies,
                mounts=mounts,
                env=env,
                datacenter=datacenter,
                image=image,
                registry_auth=registry_auth,
                model=model,
                max_concurrency=max_concurrency,
                execution_timeout_ms=execution_timeout_ms,
                flashboot=flashboot,
                scaler_type=scaler_type,
                scaler_value=scaler_value,
                min_cuda_version=min_cuda_version,
                accelerate_downloads=accelerate_downloads,
                container_disk_gb=container_disk_gb,
            )
            handle = FunctionHandle(self, fn, spec)
            self._register(spec.name, handle)
            return handle

        return decorator

    def worker_image(
        self,
        *,
        name: str,
        image: str,
        args: str | None = None,
        gpu: GpuLike | list[GpuLike] | None = None,
        cpu: str | list[str] | None = None,
        gpu_count: int = 1,
        workers: int | tuple[int, int] | None = None,
        idle_timeout: int = 60,
        mounts: Mapping[str, Volume] | None = None,
        env: dict[str, Any] | None = None,
        datacenter: str | list[str] | None = None,
        registry_auth: str | None = None,
        max_concurrency: int = 1,
        execution_timeout_ms: int = 0,
        flashboot: bool = True,
        scaler_type: str | None = None,
        scaler_value: int = DEFAULT_SCALER_VALUE,
        min_cuda_version: str | None = None,
        container_disk_gb: int | None = None,
    ) -> WorkerImageHandle:
        """declare a queue endpoint that runs a prebuilt worker image.

        the image's own handler serves jobs; nothing from this project
        runs on the worker. args replaces the image's start command
        (the container's docker args); omit it to keep the image's own.

            mock = app.worker_image(
                name="mock-worker",
                image="runpod/mock-worker:latest",
                args="python3 -u /handler.py --generator",
                gpu="ADA_24",
            )
            mock.remote(mock_return="hello")

        calls send their keyword arguments as the job input.
        """
        spec = ResourceSpec(
            kind=ResourceKind.QUEUE,
            name=name,
            gpu=gpu,
            cpu=cpu,
            gpu_count=gpu_count,
            workers=workers,
            idle_timeout=idle_timeout,
            mounts=mounts,
            env=env,
            datacenter=datacenter,
            image=image,
            registry_auth=registry_auth,
            max_concurrency=max_concurrency,
            execution_timeout_ms=execution_timeout_ms,
            flashboot=flashboot,
            scaler_type=scaler_type,
            scaler_value=scaler_value,
            min_cuda_version=min_cuda_version,
            container_disk_gb=container_disk_gb,
            image_only=True,
            docker_args=args,
        )
        handle = WorkerImageHandle(self, spec)
        self._register(spec.name, handle)
        return handle

    def task(
        self,
        *,
        name: str | None = None,
        gpu: GpuLike | list[GpuLike] | None = None,
        cpu: str | list[str] | None = None,
        gpu_count: int = 1,
        dependencies: list[str] | None = None,
        system_dependencies: list[str] | None = None,
        mounts: Mapping[str, Volume] | None = None,
        env: dict[str, Any] | None = None,
        image: str | None = None,
        registry_auth: str | None = None,
        datacenter: str | list[str] | None = None,
        min_cuda_version: str | None = None,
        accelerate_downloads: bool = True,
        container_disk_gb: int | None = None,
    ) -> Callable[[Callable], FunctionHandle]:
        """declare ephemeral pod compute from a function.

        remote task arguments and results use json in every execution
        context. use .local() for direct python execution without transport.

        gpu resources default to min_cuda_version="12.8", including custom
        images. set an explicit version to select a different host cuda floor.
        """

        def decorator(fn: Callable) -> FunctionHandle:
            spec = ResourceSpec(
                kind=ResourceKind.TASK,
                name=name or fn.__name__,
                gpu=gpu,
                cpu=cpu,
                gpu_count=gpu_count,
                dependencies=dependencies,
                system_dependencies=system_dependencies,
                mounts=mounts,
                env=env,
                image=image,
                registry_auth=registry_auth,
                datacenter=datacenter,
                min_cuda_version=min_cuda_version,
                accelerate_downloads=accelerate_downloads,
                container_disk_gb=container_disk_gb,
            )
            handle = FunctionHandle(self, fn, spec)
            self._register(spec.name, handle)
            return handle

        return decorator

    def api(
        self,
        *,
        name: str | None = None,
        gpu: GpuLike | list[GpuLike] | None = None,
        cpu: str | list[str] | None = None,
        gpu_count: int = 1,
        workers: int | tuple[int, int] | None = None,
        idle_timeout: int = 60,
        dependencies: list[str] | None = None,
        system_dependencies: list[str] | None = None,
        mounts: Mapping[str, Volume] | None = None,
        env: dict[str, Any] | None = None,
        datacenter: str | list[str] | None = None,
        image: str | None = None,
        registry_auth: str | None = None,
        model: Any | None = None,
        execution_timeout_ms: int = 0,
        flashboot: bool = True,
        scaler_type: str | None = None,
        scaler_value: int = DEFAULT_SCALER_VALUE,
        min_cuda_version: str | None = None,
        accelerate_downloads: bool = True,
        container_disk_gb: int | None = None,
    ) -> Callable[[Any], ApiHandle]:
        """declare a load-balanced serverless endpoint.

        gpu resources default to min_cuda_version="12.8", including custom
        images. set an explicit version to select a different host cuda floor.

        decorate a class with route markers for the native experience, or
        a zero-argument function returning an asgi app to serve an
        existing fastapi/starlette application:

            @app.api(name="inference", gpu=GpuType.NVIDIA_L4)
            class Inference:
                @init
                def setup(self): self.model = load()

                @post("/generate")
                async def generate(self, body: dict): ...

            @app.api(name="fast", cpu="cpu5c-2-4")
            def web():
                from fastapi import FastAPI
                server = FastAPI()
                ...
                return server

        native routes use literal paths. GET methods take only self.
        POST/PUT/PATCH/DELETE methods take self and optionally one required
        positional argument containing the complete JSON object. its
        annotation may be omitted, dict, typing.Dict, Any, dict[str, Any],
        or typing.Dict[str, Any], including imported aliases. defaults,
        keyword-only arguments, variadics, non-string dictionary keys,
        and body schemas are unsupported.
        use a fastapi factory for path/query binding and field validation.
        """

        def decorator(target: Any) -> ApiHandle:
            spec = ResourceSpec(
                kind=ResourceKind.API,
                name=name or target.__name__,
                gpu=gpu,
                cpu=cpu,
                gpu_count=gpu_count,
                workers=workers,
                idle_timeout=idle_timeout,
                dependencies=dependencies,
                system_dependencies=system_dependencies,
                mounts=mounts,
                env=env,
                datacenter=datacenter,
                image=image,
                registry_auth=registry_auth,
                model=model,
                execution_timeout_ms=execution_timeout_ms,
                flashboot=flashboot,
                scaler_type=scaler_type,
                scaler_value=scaler_value,
                min_cuda_version=min_cuda_version,
                accelerate_downloads=accelerate_downloads,
                container_disk_gb=container_disk_gb,
            )
            handle = ApiHandle(self, target, spec)
            self._register(spec.name, handle)
            return handle

        return decorator

    async def _resolve(self, spec: ResourceSpec) -> InvocationTarget:
        """resolve a resource spec to an invocation target."""
        spec.validate()
        if spec.kind is ResourceKind.TASK:
            from .context import deployed_identity
            from .targets import DeployedTaskTarget

            identity = deployed_identity()
            if identity is not None:
                return DeployedTaskTarget(self.name, identity[1], spec.name)
            handle = self._resources.get(spec.name)
            fn = getattr(handle, "_fn", None)
            return PodTarget(
                spec,
                fn,
                events=self._dev_events,
                specs=[handle.spec for handle in self._resources.values()],
            )

        ctx = current_context()

        if ctx is Context.DEV:
            target = self._dev_targets.get(spec.name)
            if target is not None:
                return target
            raise EndpointNotFound(self.name, spec.name)

        if ctx is Context.WORKER and os.getenv("RUNPOD_DEV_APP") == self.name:
            return await self._resolve_dev_sibling(spec)

        env_name = os.getenv("FLASH_ENVIRONMENT") or self.env
        return SentinelTarget(self.name, env_name, spec.name)

    async def _resolve_dev_sibling(self, spec: ResourceSpec) -> InvocationTarget:
        """find the dev endpoint for a sibling resource by name."""
        from .targets import LiveTarget

        target = self._dev_targets.get(spec.name)
        if target is not None:
            return target

        from .api import AppsApiClient
        from .utils.names import dev_endpoint_name

        wanted = dev_endpoint_name(self.name, spec.name)
        endpoints = await AppsApiClient().list_my_endpoints()
        for endpoint in endpoints:
            if endpoint["name"] == wanted:
                target = LiveTarget(endpoint["id"], spec.name)
                self._dev_targets[spec.name] = target
                return target
        raise EndpointNotFound(self.name, spec.name)

    def __repr__(self) -> str:
        return f"<App {self.name!r} resources={len(self._resources)}>"
