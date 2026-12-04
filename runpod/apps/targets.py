"""invocation targets: where a `.remote()` call actually goes.

a target is resolved per-call by App._resolve and knows how to reach one
deployed resource. all resolution is server-side (sentinel headers or the
runpod api); no local state is kept.
"""

import asyncio
import inspect
import json
import logging
import math
from abc import ABC, abstractmethod
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

import aiohttp

from .._hosts import endpoint_domain
from ..user_agent import APPS_USER_AGENT
from .errors import (
    AppHTTPError,
    EndpointNotFound,
    JobNotFound,
    RemoteExecutionError,
)
from .invoker import close_iterator
from .protocol import FORMAT_JSON, FunctionRequest
from .serialization import require_json_value
from .spec import ResourceSpec
from .utils.events import emit
from .utils.http import raise_for_status
from .utils.network import api_key as _api_key
from .utils.network import endpoint_url_base as _endpoint_url_base

log = logging.getLogger(__name__)

# the sentinel pseudo-endpoint id; ai-api resolves the real endpoint from
# the X-Flash-App / X-Flash-Environment / X-Flash-Endpoint headers.
SENTINEL_ID = "flash"

DEFAULT_TIMEOUT_SECONDS = 300.0
QUEUE_EXECUTION_HEADROOM_SECONDS = 60.0
REQUEST_MONITOR_STOP_TIMEOUT_SECONDS = 1.0

# terminal job statuses on the queue data plane
FINAL_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED", "TIMED_OUT"})


def _lb_domain() -> str:
    """host portion of the data-plane base url, for lb subdomain urls."""
    return endpoint_domain()


def _headers(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    from .utils.network import runtime_headers

    headers = {
        "Content-Type": "application/json",
        "User-Agent": APPS_USER_AGENT,
    }
    runtime = runtime_headers()
    headers.update(
        runtime if runtime is not None else {"Authorization": f"Bearer {_api_key()}"}
    )
    if extra:
        headers.update(extra)
    return headers


def args_to_input(fn: Callable, args: tuple, kwargs: dict) -> Dict[str, Any]:
    """map positional args onto parameter names so the job input is a dict."""
    sig = inspect.signature(fn)
    params = [n for n in sig.parameters if n not in ("self", "cls")]
    body: Dict[str, Any] = {}
    for i, arg in enumerate(args):
        if i >= len(params):
            raise TypeError(
                f"{fn.__name__}() got {len(args)} positional args, "
                f"expected at most {len(params)}"
            )
        if params[i] in kwargs:
            raise TypeError(
                f"{fn.__name__}() got multiple values for argument '{params[i]}'"
            )
        body[params[i]] = arg
    body.update(kwargs)
    # the platform strips empty input dicts from jobs; keep one field so
    # the worker's job polling never sees a missing input
    if not body:
        body = {"__empty": True}
    return body


def build_job_options(
    webhook: Optional[str] = None,
    execution_timeout: Optional[int] = None,
    ttl: Optional[int] = None,
    low_priority: Optional[bool] = None,
    s3_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """shape per-job queue options into the wire payload.

    these ride alongside `input` on a queue job request, matching
    the raw data-plane api's job payload.
    """
    options: Dict[str, Any] = {}
    if webhook is not None:
        options["webhook"] = webhook
    policy: Dict[str, Any] = {}
    if execution_timeout is not None:
        policy["executionTimeout"] = execution_timeout
    if ttl is not None:
        policy["ttl"] = ttl
    if low_priority is not None:
        policy["lowPriority"] = low_priority
    if policy:
        options["policy"] = policy
    if s3_config is not None:
        options["s3Config"] = s3_config
    return options


def merge_job_options(base: Dict[str, Any], new: Dict[str, Any]) -> Dict[str, Any]:
    """combine two option sets; policy fields accumulate rather than
    overwrite so chained with_options calls compose."""
    merged = dict(base)
    for key, value in new.items():
        if key == "policy" and isinstance(merged.get("policy"), dict):
            merged["policy"] = {**merged["policy"], **value}
        else:
            merged[key] = value
    return merged


def unwrap_job_output(data: Dict[str, Any]) -> Any:
    """extract output from a queue response, raising on failure."""
    output = data.get("output", data)
    require_json_value(output, "queue results must be JSON-serializable")
    if data.get("status") == "FAILED" or data.get("error"):
        err = data.get("error")
        if not err:
            if isinstance(output, dict):
                err = output.get("error")
            elif isinstance(output, list):
                err = next(
                    (
                        item["error"]
                        for item in reversed(output)
                        if isinstance(item, dict) and item.get("error")
                    ),
                    None,
                )
        raise RemoteExecutionError(f"remote execution failed: {err or 'unknown'}")
    if isinstance(output, dict) and "error" in output:
        raise RemoteExecutionError(f"remote execution failed: {output['error']}")
    return output


class InvocationTarget(ABC):
    """one resolved destination for remote calls.

    each target owns its payload shape: sentinel targets send plain
    kwargs (the deployed worker resolves functions from the unpacked
    build), live targets send the full FunctionRequest with source.
    """

    def build_payload(
        self, fn: Callable, spec: ResourceSpec, args: tuple, kwargs: dict
    ) -> Dict[str, Any]:
        from .serialization import require_json_args

        require_json_args(fn, args, kwargs)
        return {"input": args_to_input(fn, args, kwargs)}

    def unwrap(self, data: Dict[str, Any]) -> Any:
        return unwrap_job_output(data)

    @abstractmethod
    async def invoke(self, payload: Dict[str, Any], *, timeout: float) -> Any:
        """submit and wait for the result."""

    @abstractmethod
    async def submit(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """submit without waiting; returns the raw job data."""

    async def job_status(self, job_id: str) -> Dict[str, Any]:
        """fetch the current state of a submitted job."""
        raise NotImplementedError(f"{type(self).__name__} does not support job status")

    async def cancel_job(self, job_id: str) -> Dict[str, Any]:
        """cancel a submitted job."""
        raise NotImplementedError(
            f"{type(self).__name__} does not support job cancellation"
        )

    async def retry_job(self, job_id: str) -> Dict[str, Any]:
        """retry a failed or timed-out job."""
        raise NotImplementedError(f"{type(self).__name__} does not support job retries")

    def stream_job(self, job_id: str, *, timeout: float) -> AsyncIterator[Any]:
        """yield partial outputs of a generator job as they arrive."""
        raise NotImplementedError(
            f"{type(self).__name__} does not support job streaming"
        )

    async def wait(
        self,
        job_data: Dict[str, Any],
        *,
        timeout: float,
        on_status: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Any:
        """wait for a submitted job to finish and return its output."""
        raise NotImplementedError(f"{type(self).__name__} does not support job polling")

    async def request(
        self, method: str, path: str, body: Any = None, *, timeout: float
    ) -> Any:
        """plain http call (lb resources only)."""
        raise NotImplementedError(f"{type(self).__name__} does not serve http routes")


# transient statuses are retried only for idempotent requests; a failed
# submission response does not prove the job was rejected.
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504, 520, 522, 524})
RETRY_ATTEMPTS = 4
JOB_PROPAGATION_ATTEMPTS = 7
RETRY_BASE_DELAY = 0.5

# problem-details "detail" the queue api returns when the endpoint is missing
ENDPOINT_NOT_FOUND_DETAIL = "endpoint not found"


def _is_endpoint_not_found(body: str) -> bool:
    """true when a 404 body says the endpoint, not the job, is missing."""
    try:
        problem = json.loads(body)
    except ValueError:
        return False
    return (
        isinstance(problem, dict) and problem.get("detail") == ENDPOINT_NOT_FOUND_DETAIL
    )


async def _request_json(
    method: str,
    url: str,
    headers: Dict[str, str],
    timeout: float,
    *,
    payload: Any = None,
    app_name: str = "",
    resource_name: str = "",
    retry_not_found: bool = False,
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    """http json call with exponential backoff on transient failures."""
    require_json_value(payload, "remote request body must be JSON-serializable")
    retry_transient = method.upper() in {"GET", "HEAD", "OPTIONS"}

    client_timeout = aiohttp.ClientTimeout(total=timeout)
    last_exc: Optional[Exception] = None
    attempts = (
        JOB_PROPAGATION_ATTEMPTS
        if retry_not_found
        else RETRY_ATTEMPTS
        if retry_transient
        else 1
    )
    for attempt in range(attempts):
        if attempt:
            await asyncio.sleep(RETRY_BASE_DELAY * (2 ** (attempt - 1)))
        try:
            async with aiohttp.ClientSession(timeout=client_timeout) as session:
                async with session.request(
                    method, url, json=payload, headers=headers
                ) as resp:
                    if (
                        resp.status == 404
                        and job_id is not None
                        and not retry_not_found
                    ):
                        # a 404 on a job route means either the job id or the
                        # endpoint is unknown; the problem body tells them
                        # apart. retrying cannot help either case. reuse the
                        # sanitized diagnostics.
                        try:
                            await raise_for_status(resp, job_id=job_id)
                        except AppHTTPError as exc:
                            if _is_endpoint_not_found(exc.body_excerpt):
                                raise EndpointNotFound(
                                    app_name, resource_name
                                ) from None
                            raise JobNotFound(
                                job_id, exc.method, exc.url, exc.body_excerpt
                            ) from None
                    if resp.status == 404 and job_id is None:
                        last_exc = EndpointNotFound(app_name, resource_name)
                        if retry_not_found and attempt < attempts - 1:
                            continue
                        raise last_exc
                    await raise_for_status(resp, job_id=job_id)
                    return await resp.json()
        except AppHTTPError as exc:
            if (exc.status == 404 and retry_not_found) or (
                exc.status in RETRYABLE_STATUSES and retry_transient
            ):
                last_exc = exc
                continue
            raise
        except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as exc:
            if not retry_transient:
                raise
            last_exc = exc
            continue
    if last_exc is None:  # pragma: no cover - loop always runs once
        raise RuntimeError("request retry loop exited cleanly")
    raise last_exc


JOB_ROUTE_PREFIXES = ("status/", "stream/", "cancel/", "retry/")


def _job_id_from_path(path: str) -> Optional[str]:
    """return the job id for job-scoped routes, None for endpoint routes."""
    for prefix in JOB_ROUTE_PREFIXES:
        if path.startswith(prefix):
            return path[len(prefix) :]
    return None


async def _post_json(
    url: str,
    payload: Any,
    headers: Dict[str, str],
    timeout: float,
    *,
    app_name: str = "",
    resource_name: str = "",
) -> Dict[str, Any]:
    return await _request_json(
        "POST",
        url,
        headers,
        timeout,
        payload=payload,
        app_name=app_name,
        resource_name=resource_name,
    )


async def _get_json(
    url: str,
    headers: Dict[str, str],
    timeout: float,
    *,
    app_name: str = "",
    resource_name: str = "",
    retry_not_found: bool = False,
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    return await _request_json(
        "GET",
        url,
        headers,
        timeout,
        app_name=app_name,
        resource_name=resource_name,
        retry_not_found=retry_not_found,
        job_id=job_id,
    )


async def _wait_terminal(
    base_url: str,
    data: Dict[str, Any],
    headers: Dict[str, str],
    timeout: float,
    on_status: Optional[Callable[[Dict[str, Any]], None]] = None,
    *,
    app_name: str = "",
    resource_name: str = "",
) -> Dict[str, Any]:
    """poll /status until the job reaches a terminal state.

    on_status receives every payload, including admission and completion,
    so observers can attach to the assigned worker.
    """
    import time

    if on_status is not None:
        on_status(data)
    deadline = time.monotonic() + timeout
    interval = 0.5
    # observed polls (dev sessions) stay tight so the worker id
    # surfaces fast enough for log streams to attach in realtime
    max_interval = 1.0 if on_status is not None else 5.0
    while data.get("status") not in FINAL_STATUSES:
        job_id = data.get("id")
        if not job_id:
            raise RemoteExecutionError(
                "non-terminal job response is missing a job id "
                f"(status: {data.get('status', 'UNKNOWN')})"
            )
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"job {job_id} did not complete within {timeout}s "
                f"(last status: {data.get('status', 'UNKNOWN')})"
            )
        await asyncio.sleep(interval)
        interval = min(interval * 1.5, max_interval)
        data = await _get_json(
            f"{base_url}/status/{job_id}",
            headers,
            30.0,
            app_name=app_name,
            resource_name=resource_name,
            retry_not_found=True,
            job_id=job_id,
        )
        if on_status is not None:
            on_status(data)
    return data


class QueueClient:
    """queue data-plane client for a single endpoint id.

    owns the run/runsync/status/cancel/retry routes and the lb subdomain
    for http resources. targets compose it with their own routing
    headers: the sentinel client carries flash headers, a live client
    carries plain auth headers.
    """

    def __init__(
        self,
        endpoint_id: str,
        headers: Callable[[], Dict[str, str]],
        *,
        app_name: str = "",
        resource_name: str = "",
    ):
        self.endpoint_id = endpoint_id
        self._headers = headers
        self._app_name = app_name
        self._resource_name = resource_name

    @property
    def base_url(self) -> str:
        return f"{_endpoint_url_base()}/{self.endpoint_id}"

    async def _call(
        self,
        method: str,
        path: str,
        payload: Any = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> Dict[str, Any]:
        return await _request_json(
            method,
            f"{self.base_url}/{path}",
            self._headers(),
            timeout,
            payload=payload,
            app_name=self._app_name,
            resource_name=self._resource_name,
            retry_not_found=path.startswith("status/"),
            job_id=_job_id_from_path(path),
        )

    async def run(
        self, payload: Dict[str, Any], *, timeout: float = DEFAULT_TIMEOUT_SECONDS
    ) -> Dict[str, Any]:
        return await self._call("POST", "run", payload, timeout)

    async def invoke(
        self,
        payload: Dict[str, Any],
        *,
        timeout: float,
        on_status: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        import time

        policy = payload.get("policy")
        execution_timeout = (
            policy.get("executionTimeout") if isinstance(policy, dict) else None
        )
        try:
            if (
                isinstance(execution_timeout, (int, float))
                and not isinstance(execution_timeout, bool)
                and math.isfinite(execution_timeout)
                and execution_timeout > 0
            ):
                timeout = max(
                    timeout, execution_timeout / 1000 + QUEUE_EXECUTION_HEADROOM_SECONDS
                )
        except OverflowError:
            raise ValueError(
                "execution_timeout is too large for the client timeout"
            ) from None
        start = time.monotonic()
        # leave transport headroom for the server to return a pollable job id.
        wait_ms = int(min(90.0, max(1.0, timeout - 1.0)) * 1000)
        if on_status is not None:
            wait_ms = 1000
        data = await self._call("POST", f"runsync?wait={wait_ms}", payload, timeout)
        return await self.wait(
            data,
            timeout=max(0.0, timeout - (time.monotonic() - start)),
            on_status=on_status,
        )

    async def status(self, job_id: str) -> Dict[str, Any]:
        return await self._call("GET", f"status/{job_id}")

    async def cancel(self, job_id: str) -> Dict[str, Any]:
        return await self._call("POST", f"cancel/{job_id}")

    async def retry(self, job_id: str) -> Dict[str, Any]:
        return await self._call("POST", f"retry/{job_id}")

    async def stream(self, job_id: str, *, timeout: float) -> AsyncIterator[Any]:
        """yield partial outputs from /stream until the job is terminal.

        the route long-polls (wait=) and drains buffered chunks, so each
        call returns quickly with whatever is available.
        """
        import time

        deadline = time.monotonic() + timeout
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"job {job_id} stream did not complete within {timeout}s"
                )
            data = await self._call("GET", f"stream/{job_id}")
            if data.get("status") == "FAILED" or data.get("error"):
                unwrap_job_output(data)
            for chunk in data.get("stream") or []:
                require_json_value(
                    chunk.get("output"), "queue results must be JSON-serializable"
                )
                yield chunk.get("output")
            if data.get("status") in FINAL_STATUSES:
                return

    async def wait(
        self,
        data: Dict[str, Any],
        *,
        timeout: float,
        on_status: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        return await _wait_terminal(
            self.base_url,
            data,
            self._headers(),
            timeout,
            on_status,
            app_name=self._app_name,
            resource_name=self._resource_name,
        )

    async def http(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> Any:
        """plain http call through the endpoint's lb subdomain."""
        require_json_value(body, "api request body must be JSON-serializable")
        url = f"https://{self.endpoint_id}.{_lb_domain()}{path}"
        client_timeout = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            async with session.request(
                method, url, json=body, headers=self._headers()
            ) as resp:
                if resp.status == 404 and self._app_name:
                    raise EndpointNotFound(self._app_name, self._resource_name)
                await raise_for_status(resp)
                text = await resp.text()
        try:
            result = json.loads(text)
        except json.JSONDecodeError:
            return text
        require_json_value(result, "api results must be JSON-serializable")
        return result


class SentinelTarget(InvocationTarget):
    """routes through the sentinel endpoint; ai-api resolves the real
    endpoint server-side from app/env/resource headers.

    used for deployed resources from every context (worker-to-worker and
    local caller alike), which is what makes resolution stateless.
    """

    def __init__(self, app_name: str, env_name: str, resource_name: str):
        self.app_name = app_name
        self.env_name = env_name
        self.resource_name = resource_name
        self._client = QueueClient(
            SENTINEL_ID,
            self._sentinel_headers,
            app_name=app_name,
            resource_name=resource_name,
        )

    def _sentinel_headers(self) -> Dict[str, str]:
        from .utils.network import validate_runtime_target

        validate_runtime_target(self.app_name, self.env_name)
        return _headers(
            {
                "X-Flash-App": self.app_name,
                "X-Flash-Environment": self.env_name,
                "X-Flash-Endpoint": self.resource_name,
            }
        )

    async def invoke(
        self, payload: Dict[str, Any], *, timeout: float = DEFAULT_TIMEOUT_SECONDS
    ) -> Any:
        data = await self._client.invoke(payload, timeout=timeout)
        return self.unwrap(data)

    async def submit(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return await self._client.run(payload)

    async def job_status(self, job_id: str) -> Dict[str, Any]:
        return await self._client.status(job_id)

    async def cancel_job(self, job_id: str) -> Dict[str, Any]:
        return await self._client.cancel(job_id)

    async def retry_job(self, job_id: str) -> Dict[str, Any]:
        return await self._client.retry(job_id)

    def stream_job(
        self, job_id: str, *, timeout: float = DEFAULT_TIMEOUT_SECONDS
    ) -> AsyncIterator[Any]:
        return self._client.stream(job_id, timeout=timeout)

    async def wait(
        self,
        job_data: Dict[str, Any],
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        on_status: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Any:
        data = await self._client.wait(job_data, timeout=timeout, on_status=on_status)
        return self.unwrap(data)

    async def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> Any:
        return await self._client.http(method, path, body, timeout=timeout)


class LiveTarget(InvocationTarget):
    """a dev-session live endpoint: source code ships with every request,
    so the worker executes whatever is currently on disk.

    provisioning of the live endpoint itself is owned by the dev session
    (see runpod.apps.dev); this target only speaks to an endpoint id.
    when an event sink is attached, each call gets a dispatch line,
    live worker status/log feed, and a completion line.
    """

    def __init__(
        self,
        endpoint_id: str,
        resource_name: str = "",
        events: Optional[object] = None,
        api=None,
    ):
        self.endpoint_id = endpoint_id
        self.resource_name = resource_name
        self.events = events
        self.api = api
        self._client = QueueClient(endpoint_id, _headers)
        self._source_target: Optional[Any] = None
        self._source_resource: str = ""
        self._source_spec: Optional[ResourceSpec] = None
        # source hash the worker last confirmed; None forces a sync
        self._synced_hash: Optional[str] = None
        self._sync_lock = asyncio.Lock()
        # overlapping api requests share one monitor so each worker log
        # line is shown once
        self._request_monitor: Any = None
        self._request_monitor_lock = asyncio.Lock()
        self._requests_in_flight = 0

    def attach_source(
        self, target: Any, resource: str, spec: Optional[ResourceSpec] = None
    ) -> None:
        """register the object whose module backs this api resource.

        live api endpoints materialize their routes from module source
        pushed over /_runpod/sync (once per source change), keeping dev
        behavior identical to deployed. the spec rides along so the
        worker can install the resource's dependencies before @init.
        """
        self._source_target = target
        self._source_resource = resource
        self._source_spec = spec

    async def _sync_source(self, timeout: float) -> None:
        """push the current module source to the worker if it changed."""
        if self._source_target is None:
            return
        import hashlib

        from .serialization import get_function_source

        async with self._sync_lock:
            source = get_function_source(self._source_target)
            digest = hashlib.sha256(source.encode()).hexdigest()
            if digest == self._synced_hash:
                return
            url = f"https://{self.endpoint_id}.{_lb_domain()}/_runpod/sync"
            payload: Dict[str, Any] = {
                "source": source,
                "resource": self._source_resource,
            }
            if self._source_spec is not None:
                payload["dependencies"] = self._source_spec.dependencies
                payload["system_dependencies"] = self._source_spec.system_dependencies
            await _post_json(url, payload, _headers(), timeout)
            self._synced_hash = digest

    def build_payload(
        self, fn: Callable, spec: ResourceSpec, args: tuple, kwargs: dict
    ) -> Dict[str, Any]:
        from .serialization import get_function_source, require_json_args

        # queue arguments are plain json, the same contract deployed
        # workers serve; non-json arguments fail here in dev exactly as
        # they would against a deployed endpoint
        require_json_args(fn, args, kwargs)
        request = FunctionRequest(
            function_name=fn.__name__,
            function_code=get_function_source(fn),
            args=list(args),
            kwargs=dict(kwargs),
            dependencies=spec.dependencies,
            system_dependencies=spec.system_dependencies,
            accelerate_downloads=spec.accelerate_downloads,
            serialization_format=FORMAT_JSON,
        )
        return {"input": request.to_input()}

    def unwrap(self, data: Dict[str, Any]) -> Any:
        output = unwrap_job_output(data)
        # the live handler is a generator handler, so job output is an
        # aggregated list: one plain response for normal functions,
        # __stream__-marked chunk envelopes for generator functions
        if isinstance(output, list):
            if (
                len(output) == 1
                and isinstance(output[0], dict)
                and not output[0].get("__stream__")
            ):
                return self._unwrap_response(output[0])
            return [self._unwrap_response(o) for o in output]
        return self._unwrap_response(output)

    def _unwrap_response(self, output: Any) -> Any:
        require_json_value(output, "queue results must be JSON-serializable")
        if isinstance(output, dict) and "success" in output:
            from .serialization import unwrap_function_response

            return unwrap_function_response(output)
        return output

    def _monitor(self, *, follow_pool: bool = False):
        if self.events is None:
            return None
        from .monitor import WorkerMonitor

        return WorkerMonitor(
            self.endpoint_id,
            self.resource_name,
            self.events,
            api=self.api,
            follow_pool=follow_pool,
        )

    async def invoke(
        self, payload: Dict[str, Any], *, timeout: float = DEFAULT_TIMEOUT_SECONDS
    ) -> Any:
        import time

        monitor = self._monitor()
        emit(self.events, "dispatch", self.resource_name)
        start = time.monotonic()
        if monitor is not None:
            await monitor.start()
        try:
            data = await self._client.invoke(
                payload,
                timeout=timeout,
                on_status=monitor.on_status if monitor else None,
            )
            result = self.unwrap(data)
        except Exception:
            emit(
                self.events,
                "request_failed",
                self.resource_name,
                time.monotonic() - start,
            )
            raise
        finally:
            if monitor is not None:
                await monitor.stop()
        emit(
            self.events,
            "request_completed",
            self.resource_name,
            time.monotonic() - start,
        )
        return result

    async def submit(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return await self._client.run(payload)

    async def job_status(self, job_id: str) -> Dict[str, Any]:
        return await self._client.status(job_id)

    async def cancel_job(self, job_id: str) -> Dict[str, Any]:
        return await self._client.cancel(job_id)

    async def retry_job(self, job_id: str) -> Dict[str, Any]:
        return await self._client.retry(job_id)

    async def stream_job(
        self, job_id: str, *, timeout: float = DEFAULT_TIMEOUT_SECONDS
    ) -> AsyncIterator[Any]:
        # live workers stream serialized chunk envelopes through the
        # same /stream route deployed workers use
        stream = self._client.stream(job_id, timeout=timeout)
        try:
            async for chunk in stream:
                yield self._unwrap_response(chunk)
        finally:
            await close_iterator(stream)

    async def wait(
        self,
        job_data: Dict[str, Any],
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        on_status: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Any:
        data = await self._client.wait(job_data, timeout=timeout, on_status=on_status)
        return self.unwrap(data)

    async def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> Any:
        import time

        start = None
        registered = False
        try:
            async with self._request_monitor_lock:
                emit(self.events, "dispatch", self.resource_name, f"{method} {path}")
                start = time.monotonic()
                if self._request_monitor is None:
                    try:
                        self._request_monitor = self._monitor(follow_pool=True)
                        if self._request_monitor is not None:
                            await self._request_monitor.start()
                    except BaseException:
                        await self._stop_request_monitor()
                        raise
                self._requests_in_flight += 1
                registered = True
            require_json_value(body, "api request body must be JSON-serializable")
            await self._sync_source(timeout)
            result = await self._client.http(method, path, body, timeout=timeout)
        except Exception:
            if start is not None:
                emit(
                    self.events,
                    "request_failed",
                    self.resource_name,
                    time.monotonic() - start,
                )
            raise
        finally:
            if registered:
                elapsed = time.monotonic() - start
                cleanup = asyncio.create_task(self._release_request_monitor())
                cancelled = False
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        cancelled = True
                cleanup.result()
                if cancelled:
                    raise asyncio.CancelledError
        emit(
            self.events,
            "request_completed",
            self.resource_name,
            elapsed,
        )
        return result

    async def _release_request_monitor(self) -> None:
        async with self._request_monitor_lock:
            self._requests_in_flight -= 1
            if not self._requests_in_flight:
                await self._stop_request_monitor()

    async def _stop_request_monitor(self) -> None:
        try:
            if self._request_monitor is not None:
                await asyncio.wait_for(
                    self._request_monitor.stop(),
                    timeout=REQUEST_MONITOR_STOP_TIMEOUT_SECONDS,
                )
        except asyncio.TimeoutError:
            log.debug(
                "worker monitor cleanup for %s exceeded %ss. worker logs may be incomplete",
                self.resource_name,
                REQUEST_MONITOR_STOP_TIMEOUT_SECONDS,
            )
        finally:
            self._request_monitor = None


def _validate_task_payload(payload: Dict[str, Any]) -> None:
    message = "tasks accept only JSON args and kwargs"
    if (
        not isinstance(payload, dict)
        or set(payload) != {"args", "kwargs"}
        or not isinstance(payload["args"], list)
        or not isinstance(payload["kwargs"], dict)
        or any(not isinstance(key, str) for key in payload["kwargs"])
    ):
        raise ValueError(message)
    require_json_value(payload, message)


class _TaskTarget(InvocationTarget):
    """shared execution, result collection, and cleanup for task targets."""

    @abstractmethod
    def _execution(self, payload, timeout=None):
        raise NotImplementedError

    async def invoke(
        self, payload: Dict[str, Any], *, timeout: Optional[float] = None
    ) -> Any:
        import time

        from .tasks import finish_cleanup, unwrap_task_response

        name = self.resource_name
        hardware = self.hardware
        emit(self.events, "dispatch", name)
        emit(self.events, "task_status", name, f"provisioning pod on {hardware}")
        start = time.monotonic()

        stream = None
        execution = self._execution(payload, timeout)
        try:
            await execution.start()
            if execution.pod_id:
                emit(
                    self.events,
                    "task_status",
                    name,
                    f"pod {execution.pod_id[:12]} waiting for runtime",
                )
                if self.events is not None:
                    from .monitor import PodLogStream

                    stream = PodLogStream(execution.pod_id, name, self.events)
                    stream.attach()
            await execution.wait_ready()
            emit(self.events, "worker_ready", name, execution.pod_id or "")
            response = await execution.execute(payload, timeout)
            result = unwrap_task_response(response)
        except Exception:
            emit(
                self.events,
                "request_failed",
                name,
                time.monotonic() - start,
            )
            raise
        finally:

            async def cleanup():
                try:
                    if stream is not None:
                        await stream.stop()
                finally:
                    await execution.terminate()

            await finish_cleanup(cleanup())
        emit(
            self.events,
            "request_completed",
            name,
            time.monotonic() - start,
        )
        return result

    async def submit(self, payload: Dict[str, Any]) -> Any:
        from .tasks import TaskJob, finish_cleanup

        execution = self._execution(payload)
        try:
            await execution.start()
            await execution.wait_ready()
            await execution.submit(payload)
        except BaseException:
            await finish_cleanup(execution.terminate())
            raise
        return TaskJob(execution)


class PodTarget(_TaskTarget):
    """ephemeral pod execution for @app.task: provision a pod, run the
    function body, collect the result, terminate.

    tasks run to completion far beyond the queue data plane's sync
    window, so the transport is a direct http channel to a single-shot
    runner on the pod (see runpod.apps.tasks).
    """

    def __init__(
        self,
        spec: ResourceSpec,
        fn: Callable,
        events: Optional[object] = None,
        *,
        specs: Optional[List[ResourceSpec]] = None,
    ):
        self.spec = spec
        self.fn = fn
        self.events = events
        self.specs = specs
        self.resource_name = spec.name
        self.hardware = ",".join(spec.cpu or spec.gpu or ["any"])

    def _execution(self, payload, timeout=None):
        from .tasks import TaskExecution

        return TaskExecution(self.spec, specs=self.specs)

    def build_payload(
        self, fn: Callable, spec: ResourceSpec, args: tuple, kwargs: dict
    ) -> Dict[str, Any]:
        from .serialization import get_function_source

        _validate_task_payload({"args": list(args), "kwargs": kwargs})
        request = FunctionRequest(
            function_name=fn.__name__,
            function_code=get_function_source(fn),
            args=list(args),
            kwargs=dict(kwargs),
            dependencies=spec.dependencies,
            system_dependencies=spec.system_dependencies,
            accelerate_downloads=spec.accelerate_downloads,
            serialization_format=FORMAT_JSON,
        )
        return request.to_input()


class DeployedTaskTarget(_TaskTarget):
    """invoke an approved deployed task without transmitting source or specs."""

    def __init__(self, app, env, name, events=None):
        self.app_name = app
        self.env_name = env
        self.resource_name = name
        self.hardware = "approved resources"
        self.events = events

    def _execution(self, payload, timeout=None):
        from .tasks import DeployedTaskExecution

        _validate_task_payload(payload)
        return DeployedTaskExecution(
            self.app_name, self.env_name, self.resource_name, timeout=timeout
        )

    def build_payload(self, fn, spec, args, kwargs):
        return {"args": list(args), "kwargs": kwargs}
