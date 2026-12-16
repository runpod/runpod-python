"""stubs for resources deployed from other codebases.

when you know a resource exists but don't have its source, a stub gives
you the same invocation surface as a local handle:

    external_queue = runpod.Queue(app="other-app", name="transcribe")
    external_queue.remote(audio_url="https://...")

    external_api = runpod.Api(app="other-app", name="inference")
    external_api.post("/generate", {"prompt": "hi"})

queue and api stubs resolve through the sentinel; task stubs use the
named task api.

a queue stub given image= instead declares a resource of your own app
that runs a prebuilt worker image with its own handler:

    app = runpod.App("inference")
    worker = runpod.Queue(
        app=app,
        name="worker",
        image="someone/worker:latest",
        gpu="ADA_24",
        workers=(0, 3),
    )
    worker.remote(prompt="hi") local clients use account credentials, subject to their
permissions. deployed workers use runtime credentials and can target
only their own app and environment, including when using stubs.
"""

import copy
import os
from collections.abc import AsyncIterator, Mapping
from typing import Any, Protocol

from .discovery_state import DiscoveryInvocationError, in_discovery
from .errors import InvalidResourceError
from .gpu import GpuLike
from .invoker import Invoker, StreamInvoker, close_iterator
from .job import Job
from .spec import ResourceKind, ResourceSpec
from .targets import InvocationTarget, SentinelTarget, empty_input
from .volume import Volume

DEFAULT_ENV = "default"


class DeclaringApp(Protocol):
    """what Queue(image=...) needs from the App it declares a resource on.

    a protocol rather than an import of App: app imports this module to
    register image queues, so importing app here would be cyclic.
    """

    name: str
    env: str

    def _register(self, name: str, handle: Any) -> None: ...

    async def _resolve(self, spec: ResourceSpec) -> InvocationTarget: ...


class _StubBase:
    def __init__(
        self,
        *,
        app: str,
        name: str | None = None,
        id: str | None = None,
        env: str | None = None,
    ) -> None:
        if (name is None) == (id is None):
            raise ValueError("provide exactly one of name= or id=")
        self.app_name = app
        self.resource_name = name
        self.resource_id = id
        self.env = env or os.getenv("FLASH_ENVIRONMENT") or DEFAULT_ENV

    def _target(self) -> SentinelTarget:
        # id-based stubs still route through the sentinel; the id is
        # passed as the resource key and resolved server-side
        resource = self.resource_name or self.resource_id or ""
        return SentinelTarget(self.app_name, self.env, resource)


class Queue(_StubBase):
    """client for a queue resource, deployed elsewhere or from an image.

    without image= this is a client for a queue some other codebase
    deployed. with image= it declares a queue endpoint on app (an App)
    that runs the prebuilt worker image; the image's own handler serves
    jobs and nothing from this project runs on the worker. args replaces
    the image's start command (the container's docker args); omit it to
    keep the image's own. the remaining settings match app.queue, and env
    sets container variables, since the environment comes from the app.
    calls send their keyword arguments as the job input either way.
    """

    def __init__(
        self,
        *,
        app: str | DeclaringApp,
        name: str | None = None,
        id: str | None = None,
        env: str | dict[str, Any] | None = None,
        image: str | None = None,
        args: str | None = None,
        gpu: GpuLike | list[GpuLike] | None = None,
        cpu: str | list[str] | None = None,
        gpu_count: int | None = None,
        workers: int | tuple[int, int] | None = None,
        idle_timeout: int | None = None,
        mounts: Mapping[str, Volume] | None = None,
        datacenter: str | list[str] | None = None,
        registry_auth: str | None = None,
        max_concurrency: int | None = None,
        execution_timeout_ms: int | None = None,
        flashboot: bool | None = None,
        scaler_type: str | None = None,
        scaler_value: int | None = None,
        min_cuda_version: str | None = None,
        container_disk_gb: int | None = None,
    ) -> None:
        settings = {
            "args": args,
            "gpu": gpu,
            "cpu": cpu,
            "gpu_count": gpu_count,
            "workers": workers,
            "idle_timeout": idle_timeout,
            "mounts": mounts,
            "datacenter": datacenter,
            "registry_auth": registry_auth,
            "max_concurrency": max_concurrency,
            "execution_timeout_ms": execution_timeout_ms,
            "flashboot": flashboot,
            "scaler_type": scaler_type,
            "scaler_value": scaler_value,
            "min_cuda_version": min_cuda_version,
            "container_disk_gb": container_disk_gb,
        }
        given = {key: value for key, value in settings.items() if value is not None}
        self._app: DeclaringApp | None = None
        if image is None:
            app_name, env_name = _plain_stub_args(app, env, given)
            super().__init__(app=app_name, name=name, id=id, env=env_name)
        else:
            self._init_image(app, name, id, env, image, given)
        self._job_options: dict = {}
        self._bind_invokers()

    def _init_image(
        self,
        app: str | DeclaringApp,
        name: str | None,
        id: str | None,
        env: str | dict[str, Any] | None,
        image: str,
        settings: dict[str, Any],
    ) -> None:
        """declare an image-only queue resource on app and register it."""
        if isinstance(app, str):
            raise InvalidResourceError(
                f"Queue(image=...) declares a resource of your own app; pass "
                f"the App object, not the name {app!r}"
            )
        if name is None or id is not None:
            raise InvalidResourceError(
                "Queue(image=...) needs name= (and no id=) for the new resource"
            )
        if isinstance(env, str):
            raise InvalidResourceError(
                f"resource '{name}': the environment comes from the App "
                f"(App(env=...)); env= on Queue(image=...) sets container "
                f"variables"
            )
        if settings.get("max_concurrency", 1) != 1:
            raise InvalidResourceError(
                f"resource '{name}': max_concurrency does not reach a prebuilt "
                f"image; set concurrency in the image's own handler (for a "
                f"runpod worker, concurrency_modifier in serverless.start)"
            )
        super().__init__(app=app.name, name=name, env=app.env)
        self._app = app
        resource_settings = {k: v for k, v in settings.items() if k != "args"}
        self.spec = ResourceSpec(
            kind=ResourceKind.QUEUE,
            name=name,
            env=env,
            image=image,
            image_only=True,
            docker_args=settings.get("args"),
            **resource_settings,
        )
        app._register(name, self)

    def _bind_invokers(self) -> None:
        self.remote = Invoker(self._remote_async)
        self.stream = StreamInvoker(self._stream_async)
        self.spawn = Invoker(self._spawn_async)
        self.job = Invoker(self._job_async)

    def with_options(
        self,
        *,
        webhook: str | None = None,
        execution_timeout: int | None = None,
        ttl: int | None = None,
        low_priority: bool | None = None,
        s3_config: dict | None = None,
    ) -> "Queue":
        """bind per-job options for the next call, returning a new stub.

        options apply per invocation and stack across chained calls; the
        original stub is untouched.
        """
        from .targets import build_job_options, merge_job_options

        new_options = build_job_options(
            webhook, execution_timeout, ttl, low_priority, s3_config
        )
        clone = self._clone()
        clone._job_options = merge_job_options(self._job_options, new_options)
        return clone

    def _clone(self) -> "Queue":
        # a shallow copy shares the app and spec, so an image queue's
        # clone resolves the same resource without registering again
        clone = copy.copy(self)
        clone._bind_invokers()
        return clone

    async def _resolve_target(self) -> InvocationTarget:
        if self._app is None:
            return self._target()
        if in_discovery():
            raise DiscoveryInvocationError(self.spec.name)
        return await self._app._resolve(self.spec)

    def _payload(self, kwargs: dict) -> dict:
        # an image queue's worker must run runpod 2.5.0 or later, which
        # accepts a job without input, so no arguments sends plain {}.
        # a plain stub keeps the placeholder; see EMPTY_INPUT_PLACEHOLDER
        if kwargs or self._app is not None:
            job_input = dict(kwargs)
        else:
            job_input = empty_input()
        payload = {"input": job_input}
        if self._job_options:
            payload.update(self._job_options)
        return payload

    async def _remote_async(self, **kwargs: Any) -> Any:
        target = await self._resolve_target()
        return await target.invoke(self._payload(kwargs))

    async def _spawn_async(self, **kwargs: Any) -> Job:
        target = await self._resolve_target()
        data = await target.submit(self._payload(kwargs))
        return Job(data, target)

    async def _stream_async(self, **kwargs: Any) -> AsyncIterator[Any]:
        target = await self._resolve_target()
        data = await target.submit(self._payload(kwargs))
        stream = target.stream_job(data["id"])
        try:
            async for chunk in stream:
                yield chunk
        finally:
            await close_iterator(stream)

    async def _job_async(self, job_id: str) -> Job:
        return Job(
            {"id": job_id, "status": "UNKNOWN"},
            await self._resolve_target(),
        )

    def __repr__(self) -> str:
        if self._app is not None:
            return f"<Queue {self.app_name}/{self.resource_name} image={self.spec.image!r}>"
        ref = self.resource_name or self.resource_id
        return f"<Queue stub {self.app_name}/{ref}>"


def _plain_stub_args(
    app: str | DeclaringApp, env: str | dict[str, Any] | None, settings: dict[str, Any]
) -> tuple[str, str | None]:
    """the app and environment names of a stub that declares no resource.

    raises when resource settings are given without image=.
    """
    if not isinstance(app, str):
        raise InvalidResourceError(
            f"Queue(app=<App {app.name!r}>) declares a resource and needs "
            f"image=; to call a queue of another app, pass its name"
        )
    if isinstance(env, dict) or settings:
        names = sorted(settings) + (["env"] if isinstance(env, dict) else [])
        raise InvalidResourceError(
            f"{', '.join(names)} only apply to Queue(image=...); a stub "
            f"calls a resource that is already deployed"
        )
    return app, None if isinstance(env, dict) else env


class Task(_StubBase):
    """client for an approved task deployed in a flash environment."""

    def __init__(self, *, app: str, name: str, env: str | None = None):
        super().__init__(app=app, name=name, env=env)
        if not app or not name:
            raise ValueError("task app and name must be non-empty")
        self.remote = Invoker(self._remote_async)
        self.spawn = Invoker(self._spawn_async)

    def _target(self):
        from .targets import DeployedTaskTarget

        return DeployedTaskTarget(self.app_name, self.env, self.resource_name)

    async def _remote_async(self, *args: Any, **kwargs: Any) -> Any:
        target = self._target()
        return await target.invoke(target.build_payload(None, None, args, kwargs))

    async def _spawn_async(self, *args: Any, **kwargs: Any) -> Any:
        target = self._target()
        return await target.submit(target.build_payload(None, None, args, kwargs))

    def __repr__(self):
        return f"<Task stub {self.app_name}/{self.resource_name}>"


class _StubRouteCaller:
    __slots__ = ("_stub", "_method")

    def __init__(self, stub: "Api", method: str):
        self._stub = stub
        self._method = method

    def __call__(self, path: str, body: Any = None, **kwargs: Any) -> Any:
        from .context import block

        return block(self.aio(path, body, **kwargs))

    async def aio(self, path: str, body: Any = None, **kwargs: Any) -> Any:
        return await self._stub._target().request(self._method, path, body, **kwargs)


class Api(_StubBase):
    """client for an api resource deployed elsewhere."""

    def __init__(
        self,
        *,
        app: str,
        name: str | None = None,
        id: str | None = None,
        env: str | None = None,
    ) -> None:
        super().__init__(app=app, name=name, id=id, env=env)
        self.get = _StubRouteCaller(self, "GET")
        self.post = _StubRouteCaller(self, "POST")
        self.put = _StubRouteCaller(self, "PUT")
        self.delete = _StubRouteCaller(self, "DELETE")
        self.patch = _StubRouteCaller(self, "PATCH")

    def __repr__(self) -> str:
        ref = self.resource_name or self.resource_id
        return f"<Api stub {self.app_name}/{ref}>"
