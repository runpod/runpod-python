"""handles returned by app decorators.

a handle replaces the decorated object and is the single way to interact
with the resource:

    @app.queue(name="transcribe", gpu=GpuType.NVIDIA_GEFORCE_RTX_4090)
    async def transcribe(audio_url: str): ...

    transcribe.remote("https://...")        # sync remote call
    await transcribe.remote.aio("https://...")
    transcribe.spawn("https://...")          # fire and forget -> job handle
    transcribe.local("https://...")          # run the body here

    for chunk in generate.stream(prompt="hi"):   # generator functions
        ...

    @transcribe.init
    def load_model(): ...                    # worker startup hook
"""

import asyncio
import inspect
import sys
import typing
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import (
    TYPE_CHECKING,
    Any,
    get_args,
    get_origin,
    get_type_hints,
)

from .._serialization import normalize_json
from .context import Context, block, current_context
from .discovery_state import DiscoveryInvocationError, in_discovery
from .errors import InvalidResourceError
from .invoker import Invoker, StreamInvoker, close_iterator
from .job import Job
from .markers import INIT_ATTR, is_init, route_of
from .spec import ResourceKind, ResourceSpec, RouteSpec
from .stubs import Queue

if TYPE_CHECKING:
    from .app import App


class FunctionHandle:
    """handle for @app.queue and @app.task functions."""

    def __init__(
        self,
        app: "App",
        fn: Callable,
        spec: ResourceSpec,
    ):
        if inspect.isclass(fn):
            raise InvalidResourceError(
                f"@app.{spec.kind.value} does not support class target '{fn.__name__}'. "
                "Decorate a function and use @function.init for worker startup "
                "initialization."
            )
        self._app = app
        self._fn = fn
        self.spec = spec
        self._init_fn: Callable | None = None
        # per-job options merged into the run payload; set by with_options
        self._job_options: dict[str, Any] = {}

        self.remote = Invoker(self._remote_async, sync_factory=self._remote_sync)
        self.stream = StreamInvoker(self._stream_async)
        self.spawn = Invoker(self._spawn_async)
        self.job = Invoker(self._job_async)

        self.__name__ = getattr(fn, "__name__", spec.name)
        self.__doc__ = getattr(fn, "__doc__", None)
        self.__wrapped__ = fn

    def with_options(
        self,
        *,
        webhook: str | None = None,
        execution_timeout: int | None = None,
        ttl: int | None = None,
        low_priority: bool | None = None,
        s3_config: dict[str, Any] | None = None,
    ) -> "FunctionHandle":
        """bind per-job options for the next call, returning a new handle.

            transcribe.with_options(webhook="https://...").spawn(url)

        options apply per invocation and stack across chained calls;
        the original handle is untouched. queue only: tasks run on a
        dedicated pod and take no job payload options.
        """
        from .targets import build_job_options, merge_job_options

        if self.spec.kind is ResourceKind.TASK:
            raise InvalidResourceError(
                "per-job options apply only to @app.queue functions; "
                "tasks run on a dedicated pod"
            )
        new_options = build_job_options(
            webhook, execution_timeout, ttl, low_priority, s3_config
        )
        clone = FunctionHandle(self._app, self._fn, self.spec)
        clone._init_fn = self._init_fn
        clone._job_options = merge_job_options(self._job_options, new_options)
        return clone

    def init(self, fn: Callable) -> Callable:
        """register a worker-startup hook; runs before the worker is ready,
        never locally."""
        setattr(fn, INIT_ATTR, True)
        self._init_fn = fn
        return fn

    def local(self, *args: Any, **kwargs: Any) -> Any:
        """run the function body here. returns a coroutine iff the
        function is async."""
        return self._fn(*args, **kwargs)

    def _call_local_sync(self, *args: Any, **kwargs: Any) -> Any:
        result = self._fn(*args, **kwargs)
        return list(result) if inspect.isgenerator(result) else result

    @staticmethod
    def _json_value(value: Any) -> Any:
        try:
            return normalize_json(value)
        except TypeError:
            raise ValueError(
                "remote arguments and results must be JSON-serializable"
            ) from None

    @staticmethod
    async def _await_local_result(result: Any) -> Any:
        if inspect.isawaitable(result):
            result = await result
        if inspect.isasyncgen(result):
            return [chunk async for chunk in result]
        return list(result) if inspect.isgenerator(result) else result

    def _remote_sync(self, *args: Any, **kwargs: Any) -> Any:
        if (
            current_context() is Context.WORKER
            and self._is_current_worker()
            and not inspect.iscoroutinefunction(self._fn)
            and not inspect.isasyncgenfunction(self._fn)
        ):
            self._guard_discovery()
            self.spec.validate()
            args, kwargs = self._json_value([args, kwargs])
            result = self._call_local_sync(*args, **kwargs)
            if inspect.isawaitable(result) or inspect.isasyncgen(result):
                result = block(self._await_local_result(result))
            return self._json_value(result)
        return block(self._remote_async(*args, **kwargs))

    async def _remote_async(self, *args: Any, **kwargs: Any) -> Any:
        self._guard_discovery()
        self.spec.validate()
        ctx = current_context()

        if ctx is Context.WORKER and self._is_current_worker():
            args, kwargs = self._json_value([args, kwargs])
            if inspect.iscoroutinefunction(self._fn) or inspect.isasyncgenfunction(
                self._fn
            ):
                result = self._fn(*args, **kwargs)
            else:
                result = await asyncio.to_thread(self._call_local_sync, *args, **kwargs)
            return self._json_value(await self._await_local_result(result))

        target = await self._app._resolve(self.spec)
        payload = target.build_payload(self._fn, self.spec, args, kwargs)
        return await target.invoke(self._apply_options(payload))

    async def _stream_async(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        """invoke a generator function remotely, yielding partial outputs
        as the worker produces them."""
        self._guard_discovery()
        self.spec.validate()
        self._guard_generator()
        ctx = current_context()

        if ctx is Context.WORKER and self._is_current_worker():
            args, kwargs = self._json_value([args, kwargs])
            gen = self._fn(*args, **kwargs)
            try:
                if inspect.isasyncgen(gen):
                    async for chunk in gen:
                        yield self._json_value(chunk)
                else:
                    for chunk in gen:
                        yield self._json_value(chunk)
            finally:
                await close_iterator(gen)
            return

        target = await self._app._resolve(self.spec)
        payload = target.build_payload(self._fn, self.spec, args, kwargs)
        data = await target.submit(self._apply_options(payload))
        stream = target.stream_job(data["id"])
        try:
            async for chunk in stream:
                yield chunk
        finally:
            await close_iterator(stream)

    def _guard_generator(self) -> None:
        if self.spec.kind is ResourceKind.TASK:
            raise InvalidResourceError(
                "tasks do not stream; use @app.queue for generator functions"
            )
        if not (
            inspect.isgeneratorfunction(self._fn)
            or inspect.isasyncgenfunction(self._fn)
        ):
            raise InvalidResourceError(
                f"'{self.__name__}' is not a generator function; "
                f"use .remote(...) instead"
            )

    def _apply_options(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self._job_options:
            return payload
        return {**payload, **self._job_options}

    async def _spawn_async(self, *args: Any, **kwargs: Any) -> Any:
        self._guard_discovery()
        target = await self._app._resolve(self.spec)
        payload = target.build_payload(self._fn, self.spec, args, kwargs)
        data = await target.submit(self._apply_options(payload))
        # queue targets return raw job data; task targets return a TaskJob
        if isinstance(data, dict):
            return Job(data, target)
        return data

    async def _job_async(self, job_id: str) -> Job:
        """reconnect to a submitted queue job by id."""
        if self.spec.kind is ResourceKind.TASK:
            raise InvalidResourceError(
                "task jobs cannot be reconnected by id; retain the job "
                "returned by .spawn()"
            )
        target = await self._app._resolve(self.spec)
        return Job({"id": job_id, "status": "UNKNOWN"}, target)

    def _guard_discovery(self) -> None:
        if in_discovery():
            raise DiscoveryInvocationError(self.spec.name)

    def _is_current_worker(self) -> bool:
        import os

        from .context import deployed_identity

        identity = deployed_identity()
        if identity is not None:
            return (
                self.spec.kind is not ResourceKind.TASK
                and identity[0] == self._app.name
                and identity[2] == self.spec.name
            )
        if dev_app := os.getenv("RUNPOD_DEV_APP"):
            return (
                dev_app == self._app.name
                and os.getenv("RUNPOD_DEV_RESOURCE") == self.spec.name
            )
        current = os.getenv("FLASH_RESOURCE_NAME") or os.getenv("RUNPOD_RESOURCE_NAME")
        return current is not None and current == self.spec.name

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError(
            f"'{self.__name__}' is a runpod {self.spec.kind.value} handle. "
            f"use .remote(...) to execute remotely, .local(...) to run here, "
            f"or .spawn(...) to fire and forget."
        )

    def __repr__(self) -> str:
        return (
            f"<{type(self).__name__} {self.spec.kind.value}:{self.spec.name} "
            f"app={self._app.name!r}>"
        )


class _RouteCaller:
    """client-side http verb on an ApiHandle: Inference.post("/x", body)."""

    __slots__ = ("_handle", "_method")

    def __init__(self, handle: "ApiHandle", method: str):
        self._handle = handle
        self._method = method

    def __call__(self, path: str, body: Any = None, **kwargs: Any) -> Any:
        from .context import block

        return block(self.aio(path, body, **kwargs))

    async def aio(self, path: str, body: Any = None, **kwargs: Any) -> Any:
        if in_discovery():
            raise DiscoveryInvocationError(self._handle.spec.name)
        target = await self._handle._app._resolve(self._handle.spec)
        # live targets need the module source to materialize the api
        # server-side; other targets ignore the reference
        setter = getattr(target, "attach_source", None)
        if setter is not None:
            setter(
                self._handle.__wrapped__,
                self._handle.spec.name,
                self._handle.spec,
            )
        return await target.request(self._method, path, body, **kwargs)


def _validate_native_route(cls: type, name: str, method: str, path: str) -> None:
    member = inspect.getattr_static(cls, name)
    guidance = (
        f"native API route {method} {path} ({cls.__name__}.{name}): "
        "use an instance method with no arguments after self, or one required "
        "positional JSON-object argument for POST/PUT/PATCH/DELETE. "
        "The body annotation must be omitted, dict, typing.Dict, Any, "
        "dict[str, Any], or typing.Dict[str, Any]. "
        "Use an @app.api FastAPI factory for typed path/query parameters "
        "or body schemas."
    )
    if not inspect.isfunction(member):
        raise InvalidResourceError(guidance)

    member = inspect.unwrap(member)
    annotate = getattr(member, "__annotate__", None)
    if sys.version_info >= (3, 14) and annotate is not None:
        from annotationlib import Format

        signature = inspect.signature(member, annotation_format=Format.STRING)
    else:
        signature = inspect.signature(member)
    parameters = list(signature.parameters.values())
    positional = (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    )
    if not parameters or parameters[0].kind not in positional:
        raise InvalidResourceError(guidance)
    parameters = parameters[1:]
    if len(parameters) > (0 if method == "GET" else 1):
        raise InvalidResourceError(guidance)
    if not parameters:
        return

    body = parameters[0]
    if body.kind not in positional or body.default is not inspect.Parameter.empty:
        raise InvalidResourceError(guidance)
    annotation = body.annotation
    if isinstance(annotation, str):
        localns = dict(vars(cls))
        if inspect.isfunction(annotate):
            for variable, cell in zip(
                annotate.__code__.co_freevars,
                annotate.__closure__ or (),
                strict=True,
            ):
                try:
                    localns[variable] = cell.cell_contents
                except ValueError:
                    continue
        try:
            annotation = get_type_hints(
                SimpleNamespace(__annotations__={body.name: annotation}),
                globalns=member.__globals__,
                localns=localns,
                include_extras=True,
            )[body.name]
        except (NameError, TypeError, SyntaxError, AttributeError):
            annotation = None
    valid_annotation = annotation in (
        inspect.Parameter.empty,
        dict,
        typing.Dict,  # noqa: UP006 - accepted at runtime, not an annotation
        Any,
    ) or (
        get_origin(annotation) is dict and get_args(annotation) == (str, Any)
    )
    if not valid_annotation:
        annotation_label = (
            body.annotation
            if isinstance(body.annotation, str)
            else inspect.formatannotation(body.annotation)
        )
        raise InvalidResourceError(
            f"body argument {body.name!r} has unsupported annotation "
            f"{annotation_label}. {guidance}"
        )


class ApiHandle:
    """handle for @app.api classes and asgi factories.

    route registration happens inside the decorated class via markers
    (@get/@post/...); the handle only ever makes client calls, so there is
    no decorator/client dual mode.
    """

    def __init__(self, app: "App", target: Any, spec: ResourceSpec):
        self._app = app
        self.spec = spec
        self._cls: type | None = None
        self._asgi_factory: Callable | None = None
        self._init_name: str | None = None

        if inspect.isclass(target):
            self._cls = target
            self._collect_routes(target)
        elif callable(target):
            self._asgi_factory = target
            spec.asgi_factory = getattr(target, "__qualname__", target.__name__)
        else:
            raise InvalidResourceError(
                "@app.api must decorate a class with route markers or a "
                "zero-argument function returning an asgi app"
            )

        self.get = _RouteCaller(self, "GET")
        self.post = _RouteCaller(self, "POST")
        self.put = _RouteCaller(self, "PUT")
        self.delete = _RouteCaller(self, "DELETE")
        self.patch = _RouteCaller(self, "PATCH")

        self.__name__ = getattr(target, "__name__", spec.name)
        self.__doc__ = getattr(target, "__doc__", None)
        self.__wrapped__ = target

    def _collect_routes(self, cls: type) -> None:
        seen: dict[tuple, str] = {}
        routes: list[RouteSpec] = []
        for name, member in inspect.getmembers(cls):
            route = route_of(member) or route_of(inspect.getattr_static(cls, name))
            if route is not None:
                method, path = route
                _validate_native_route(cls, name, method, path)
                if (method, path) in seen:
                    raise InvalidResourceError(
                        f"duplicate route {method} {path} on {cls.__name__}: "
                        f"'{seen[(method, path)]}' and '{name}'"
                    )
                seen[(method, path)] = name
                routes.append(RouteSpec(method=method, path=path, handler_name=name))
            if is_init(member):
                if self._init_name is not None and self._init_name != name:
                    raise InvalidResourceError(
                        f"multiple @init methods on {cls.__name__}: "
                        f"'{self._init_name}' and '{name}'"
                    )
                self._init_name = name
        if not routes:
            raise InvalidResourceError(
                f"@app.api class {cls.__name__} defines no routes; mark "
                f"methods with @get/@post/@put/@delete/@patch"
            )
        self.spec.routes = routes

    def __repr__(self) -> str:
        n_routes = len(self.spec.routes)
        return (
            f"<ApiHandle api:{self.spec.name} routes={n_routes} "
            f"app={self._app.name!r}>"
        )


class WorkerImageHandle(Queue):
    """handle for a prebuilt worker image deployed as a queue endpoint.

    the image runs its own handler, so calls send plain job input the
    way the queue client does, and resolve through the owning app so the
    same handle reaches a dev session or a deployed environment.
    """

    def __init__(self, app: "App", spec: ResourceSpec):
        super().__init__(app=app.name, name=spec.name, env=app.env)
        self._app = app
        self.spec = spec

    def _clone(self) -> "WorkerImageHandle":
        return WorkerImageHandle(self._app, self.spec)

    async def _resolve_target(self):
        if in_discovery():
            raise DiscoveryInvocationError(self.spec.name)
        return await self._app._resolve(self.spec)

    def __repr__(self) -> str:
        return (
            f"<WorkerImageHandle {self._app.name}/{self.spec.name} "
            f"image={self.spec.image!r}>"
        )
