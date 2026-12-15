"""Asynchronous REST and streaming transport for CPU sandboxes."""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import json
import math
import os
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import ExitStack, asynccontextmanager
from io import BytesIO, TextIOBase
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import IO, Any, BinaryIO
from urllib.parse import quote, urlencode

import aiohttp
from yarl import URL

from runpod import error
from runpod.api._rate_limit import _retry_after
from runpod.api.rest import (
    _build_url,
    _open_rest_response_async,
    _raise_for_status,
)

_SANDBOX_PATH = "/v2/sandboxes"
_TRANSFER_CHUNK_SIZE = 256 * 1024
_LINE_END = re.compile(r"\r\n|\r|\n")


class SandboxCreationError(error.QueryError):
    """a failed creation with a recoverable, potentially billable sandbox id."""

    def __init__(self, sandbox_id: str, cause: error.QueryError) -> None:
        super().__init__(
            cause.message,
            cause.query,
            status_code=cause.status_code,
            errors=cause.errors,
        )
        self.sandbox_id = sandbox_id


class SandboxConflictError(error.QueryError):
    """a structured rejection whose code determines whether startup can be retried."""

    def __init__(self, payload: Mapping[str, Any], method: str, path: str) -> None:
        super().__init__(
            payload.get("detail") or payload.get("title") or "Sandbox conflict",
            f"{method} {path}",
            status_code=409,
            errors=payload.get("errors"),
        )
        self.code = payload.get("code")


def _sandbox_path(sandbox_id: str) -> str:
    return f"{_SANDBOX_PATH}/{quote(sandbox_id, safe='')}"


async def _raise_response_error(
    response: aiohttp.ClientResponse,
    method: str,
    path: str,
    retry_after: float | None = None,
) -> None:
    if response.status == 401:
        _raise_for_status(response.status, {}, "", method, path)
    if 200 <= response.status < 300:
        return
    raw = await response.read()
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    sandbox_id = (
        payload.get("sandboxId") if method == "POST" and path == _SANDBOX_PATH else None
    )
    if not isinstance(sandbox_id, str) or not sandbox_id:
        sandbox_id = None
    if response.status == 409 and sandbox_id is None:
        raise SandboxConflictError(payload, method, path)
    try:
        text = raw.decode(response.charset or "utf-8", errors="replace")
    except LookupError:
        text = raw.decode("utf-8", errors="replace")
    try:
        _raise_for_status(response.status, payload, text, method, path, retry_after)
    except error.QueryError as cause:
        if sandbox_id is not None:
            raise SandboxCreationError(sandbox_id, cause) from cause
        raise
    # Redirects are deliberately not followed, including on read operations.
    raise error.QueryError(
        text or f"Unexpected HTTP status {response.status}",
        f"{method} {path}",
        status_code=response.status,
        errors=payload.get("errors"),
    )


async def _sse_lines(content: aiohttp.StreamReader) -> AsyncIterator[str]:
    """Decode only the current line, allowing arbitrary UTF-8/chunk boundaries."""
    decoder = codecs.getincrementaldecoder("utf-8-sig")()
    pending = ""
    skip_lf = False
    async for chunk in content.iter_chunked(8192):
        text = decoder.decode(chunk)
        if not text:
            continue
        if skip_lf:
            if text.startswith("\n"):
                text = text[1:]
            skip_lf = False
        text = pending + text
        start = 0
        for match in _LINE_END.finditer(text):
            yield text[start : match.start()]
            start = match.end()
        skip_lf = text.endswith("\r")
        pending = text[start:]
    pending += decoder.decode(b"", final=True)
    if pending:
        yield pending


class AsyncSandboxLogStream:
    """One SSE connection; use an async context or ``aclose`` on early exit.

    ``open`` performs the HTTP handshake without waiting for a log event.
    Exhaustion, cancellation, parsing errors and server timeout frames close
    the response. No reconnect is attempted, even when a cursor is supplied.
    """

    def __init__(
        self,
        api: AsyncSandboxAPI,
        path: str,
        params: list[tuple[str, str]],
        last_event_id: str | None,
    ) -> None:
        self._api = api
        self._path = path
        self._params = params
        self._last_event_id = last_event_id
        self._response: aiohttp.ClientResponse | None = None
        self._open_task: asyncio.Task[None] | None = None
        self._iterator: AsyncIterator[dict[str, Any]] | None = None
        self._closed = False

    async def _perform_open(self) -> None:
        try:
            if self._closed:
                raise RuntimeError("Sandbox log stream is closed")
            headers = {"Accept": "text/event-stream"}
            if self._last_event_id is not None:
                headers["Last-Event-ID"] = self._last_event_id
            self._response = await self._api._open_response(
                "GET",
                self._path,
                params=self._params,
                headers=headers,
                timeout=aiohttp.ClientTimeout(
                    total=None,
                    connect=self._api.request_timeout,
                    sock_connect=self._api.request_timeout,
                    sock_read=None,
                ),
            )
            if self._response.content_type != "text/event-stream":
                raise error.QueryError(
                    "Expected a text/event-stream sandbox log response",
                    f"GET {self._path}",
                    status_code=self._response.status,
                )
            self._iterator = self._events(self._response)
        except BaseException:
            self._dispose()
            raise

    async def open(self) -> AsyncSandboxLogStream:
        """Open once, with a bounded handshake but no total stream timeout."""
        if self._closed:
            raise RuntimeError("Sandbox log stream is closed")
        if self._open_task is None:
            self._open_task = asyncio.create_task(
                asyncio.wait_for(
                    self._perform_open(), timeout=self._api.request_timeout
                )
            )
        try:
            await self._open_task
        except BaseException:
            await self.aclose()
            raise
        return self

    def _dispose(self) -> None:
        self._closed = True
        if self._response is not None:
            self._response.close()
            self._response = None
        self._iterator = None
        self._api._streams.discard(self)

    async def aclose(self) -> None:
        """Release this stream, including a handshake still in progress."""
        self._dispose()
        if self._open_task is not None and not self._open_task.done():
            self._open_task.cancel()
            await asyncio.gather(self._open_task, return_exceptions=True)

    async def __aenter__(self) -> AsyncSandboxLogStream:
        return await self.open()

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        await self.aclose()

    def __aiter__(self) -> AsyncSandboxLogStream:
        return self

    async def __anext__(self) -> dict[str, Any]:
        if self._closed:
            raise StopAsyncIteration
        try:
            await self.open()
            assert self._iterator is not None
            return await anext(self._iterator)
        except BaseException:
            await self.aclose()
            raise

    async def _events(
        self, response: aiohttp.ClientResponse
    ) -> AsyncIterator[dict[str, Any]]:
        data: list[str] = []
        event_type = ""
        event_id: str | None = None
        async for line in _sse_lines(response.content):
            if not line:
                if event_type == "timeout":
                    return
                if event_type not in ("", "message"):
                    raise error.QueryError(
                        f"Sandbox log event {event_type!r}: " + "\n".join(data),
                        f"GET {self._path}",
                    )
                if data:
                    payload = json.loads("\n".join(data))
                    if not isinstance(payload, dict):
                        raise ValueError("Sandbox log event must be a JSON object")
                    yield {
                        "source": payload["source"],
                        "line": payload["line"],
                        "ts": payload["ts"],
                        "id": event_id,
                    }
                data = []
                event_type = ""
                continue
            if line.startswith(":"):
                continue
            field, separator, value = line.partition(":")
            if separator and value.startswith(" "):
                value = value[1:]
            if field == "data":
                data.append(value)
            elif field == "event":
                event_type = value
            elif field == "id" and "\x00" not in value:
                event_id = value
            # SSE retry directives are intentionally ignored: no reconnects.
        # Per SSE, EOF does not dispatch an event lacking its blank-line boundary.


class SandboxFileAPI:
    """Authenticated operations on one sandbox's file server."""

    def __init__(self, session: aiohttp.ClientSession, url: str, token: str):
        base = URL(url)
        if (
            not base.host
            or base.user is not None
            or base.query_string
            or base.fragment
            or base.path != "/"
            or not (
                base.scheme == "https"
                or (base.scheme == "http" and base.host in ("127.0.0.1", "::1"))
            )
        ):
            raise ValueError("Expected an HTTPS sandbox file API origin")
        self._session = session
        self._base = base
        self._token = token

    async def ready(self) -> bool:
        try:
            response = await self._session.get(
                self._base / "health", allow_redirects=False
            )
        except (aiohttp.ServerDisconnectedError, aiohttp.ClientConnectionResetError):
            return False
        async with response:
            if response.status in (404, 502, 503, 504):
                return False
            await _raise_response_error(response, "GET", "/health")
            health = await response.json()
            return (
                isinstance(health, dict)
                and health.get("service") == "runpod-fileserver"
                and health.get("status") == "ok"
            )

    @asynccontextmanager
    async def _request(
        self, method: str, path: str, **kwargs: Any
    ) -> AsyncIterator[aiohttp.ClientResponse]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept-Encoding": "identity",
        }
        if method == "PUT":
            headers["Content-Type"] = "application/octet-stream"
        async with self._session.request(
            method,
            self._base.with_path(path),
            headers=headers,
            allow_redirects=False,
            **kwargs,
        ) as response:
            if response.status == 401:
                raise error.AuthenticationError("Sandbox token was rejected")
            await _raise_response_error(
                response,
                method,
                path,
                _retry_after(response.headers.get("Retry-After")),
            )
            if response.status != 200:
                raise error.QueryError(
                    "Unexpected sandbox response", f"{method} {path}", response.status
                )
            yield response

    async def exec(
        self,
        command: Sequence[str],
        *,
        timeout_seconds: int | None,
        work_dir: str | None,
        env: Mapping[str, str] | None,
        stdin: str | None,
    ) -> dict[str, Any]:
        body = {
            "command": list(command),
            "timeout_seconds": timeout_seconds,
            "work_dir": work_dir,
            "env": dict(env) if env is not None else None,
            "stdin": stdin,
        }
        async with self._request(
            "POST",
            "/exec",
            json={k: v for k, v in body.items() if v is not None},
            timeout=aiohttp.ClientTimeout(
                total=(timeout_seconds or 20) + (self._session.timeout.total or 0)
            ),
        ) as response:
            try:
                return await response.json(content_type=None)
            except ValueError as cause:
                raise error.QueryError(
                    "Invalid sandbox execution response", "POST /exec"
                ) from cause

    async def upload_file(
        self, local_path: str | os.PathLike[str] | bytes | BinaryIO, remote_path: str
    ) -> None:
        body: IO[bytes] | bytes | AsyncIterator[bytes]
        with ExitStack() as stack:
            if isinstance(local_path, (str, os.PathLike)):
                source = stack.enter_context(
                    await asyncio.to_thread(open, local_path, "rb")
                )
                size = os.fstat(source.fileno()).st_size
                body = source
            elif isinstance(local_path, bytes):
                size = len(local_path)
                body = local_path
            else:
                if isinstance(local_path, TextIOBase) or not callable(
                    getattr(local_path, "read", None)
                ):
                    raise TypeError("Expected a path, bytes, or a binary file object")
                size = 0

                async def chunks() -> AsyncIterator[bytes]:
                    nonlocal size
                    while True:
                        chunk = await asyncio.to_thread(
                            local_path.read, _TRANSFER_CHUNK_SIZE
                        )
                        if not isinstance(chunk, bytes):
                            raise TypeError(
                                "A binary file must return bytes from read()"
                            )
                        if not chunk:
                            break
                        size += len(chunk)
                        yield chunk

                body = chunks()
            async with self._request(
                "PUT", "/files", params={"path": remote_path}, data=body
            ) as response:
                receipt = await response.json()
                if not isinstance(receipt, dict) or receipt.get("size") != size:
                    raise error.QueryError("Incomplete sandbox upload", "PUT /files")

    @staticmethod
    async def _read_download(
        response: aiohttp.ClientResponse, destination: IO[bytes]
    ) -> None:
        expected = response.headers.get("X-Content-SHA256")
        digest = hashlib.sha256()
        async for chunk in response.content.iter_chunked(_TRANSFER_CHUNK_SIZE):
            if expected:
                digest.update(chunk)
            if isinstance(destination, BytesIO):
                destination.write(chunk)
            else:
                await asyncio.to_thread(destination.write, chunk)
        if response.content_length != destination.tell():
            raise error.QueryError("Incomplete sandbox download", "GET /files")
        if expected and expected.lower() != digest.hexdigest():
            raise error.QueryError("Sandbox download checksum mismatch", "GET /files")

    async def download_file(
        self, remote_path: str, local_path: str | os.PathLike[str] | None = None
    ) -> bytes | None:
        async with self._request(
            "GET", "/files", params={"path": remote_path}
        ) as response:
            if local_path is None:
                with BytesIO() as buffer:
                    await self._read_download(response, buffer)
                    return buffer.getvalue()
            target = Path(local_path)
            staged = None
            try:
                with NamedTemporaryFile(dir=target.parent, delete=False) as temp:
                    staged = Path(temp.name)
                    await self._read_download(response, temp.file)
                staged.replace(target)
                return None
            except BaseException:
                if staged is not None:
                    staged.unlink(missing_ok=True)
                raise


class AsyncSandboxAPI:
    """Lazy, owned aiohttp transport. Each operation makes one HTTP request.

    ``close`` releases streams and sockets, but a later request can open a new
    session. Use the instance from one event loop while its session is active.
    Readiness and retry policies belong to the higher-level sandbox handles.
    quota reservations share the REST limiter by origin and API key; quota
    sleeps are bounded by ``request_timeout`` and HTTP requests are not replayed.
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        request_timeout: float = 30,
    ) -> None:
        if not math.isfinite(request_timeout) or request_timeout <= 0:
            raise ValueError("request_timeout must be a finite positive number")
        self.api_key = api_key
        self.base_url = base_url
        self.request_timeout = request_timeout
        self._session: aiohttp.ClientSession | None = None
        self._streams: set[AsyncSandboxLogStream] = set()

    def _url(self, path: str, params: list[tuple[str, str]] | None = None) -> URL:
        url = _build_url(path, self.base_url)
        if params:
            url += "?" + urlencode(params, safe="=")
        # Preserve quoted ID segments (including encoded slashes) verbatim.
        return URL(url, encoded=True)

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.request_timeout),
                cookie_jar=aiohttp.DummyCookieJar(),
            )
            # aiohttp otherwise transparently replays disconnected GET/DELETE
            # requests. it currently exposes no public switch for this policy.
            if hasattr(self._session, "_retry_connection"):
                self._session._retry_connection = False
        return self._session

    def file_api(self, url: str, token: str) -> SandboxFileAPI:
        return SandboxFileAPI(self._get_session(), url, token)

    async def _open_response(
        self,
        method: str,
        path: str,
        *,
        params: list[tuple[str, str]] | None = None,
        body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
    ) -> aiohttp.ClientResponse:
        response, retry_after = await _open_rest_response_async(
            method,
            path,
            session=self._get_session(),
            api_key=self.api_key,
            url=self._url(path, params),
            json=body,
            headers=headers,
            timeout=timeout or aiohttp.ClientTimeout(total=self.request_timeout),
            max_retries=0,
            max_rate_limit_wait=self.request_timeout,
            allow_redirects=False,
        )
        try:
            await _raise_response_error(response, method, path, retry_after)
        except BaseException:
            response.close()
            raise
        return response

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: list[tuple[str, str]] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        async with await self._open_response(
            method, path, params=params, body=body
        ) as response:
            if response.status == 204:
                return None
            try:
                payload = await response.json(content_type=None)
            except ValueError as cause:
                raise error.QueryError(
                    "Sandbox API response is not valid JSON",
                    f"{method} {path}",
                    status_code=response.status,
                ) from cause
            if not isinstance(payload, dict):
                raise error.QueryError(
                    "Sandbox API response must be a JSON object",
                    f"{method} {path}",
                    status_code=response.status,
                )
            return payload

    async def _list_volumes(self, path: str, collection: str) -> list[dict[str, Any]]:
        records = []
        params = []
        seen_cursors = set()
        while True:
            payload = await self._request("GET", path, params=params)
            page = payload.get(collection) if isinstance(payload, dict) else None
            if not isinstance(page, list) or any(
                not isinstance(record, dict) for record in page
            ):
                raise error.QueryError(
                    f"invalid {collection} list response", f"GET {path}"
                )
            pagination = payload.get("pagination")
            if not isinstance(pagination, dict) or not isinstance(
                pagination.get("hasNextPage"), bool
            ):
                raise error.QueryError(
                    f"invalid {collection} pagination response", f"GET {path}"
                )
            records.extend(page)
            if not pagination["hasNextPage"]:
                return records
            cursor = pagination.get("nextCursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                raise error.QueryError(
                    f"{collection} pagination requires a unique nextCursor",
                    f"GET {path}",
                )
            seen_cursors.add(cursor)
            params = [("cursor", cursor)]

    async def list_global_volumes(self) -> list[dict[str, Any]]:
        return await self._list_volumes("/v2/global-volumes", "globalVolumes")

    async def create_global_volume(self, name: str) -> dict[str, Any]:
        payload = await self._request("POST", "/v2/global-volumes", body={"name": name})
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("id"), str)
            or not payload["id"]
        ):
            raise error.QueryError(
                "global volume creation returned an invalid response; "
                "the volume may have been created, check existing volumes before retrying",
                "POST /v2/global-volumes",
            )
        return payload

    async def list_network_volumes(self) -> list[dict[str, Any]]:
        """list storage through this handle's credentials and control-plane URL."""
        return await self._list_volumes("/v2/network-volumes", "networkVolumes")

    async def network_volume_datacenters(self) -> set[str]:
        payload = await self._request("GET", "/v2/catalog/datacenters")
        datacenters = payload.get("dataCenters") if isinstance(payload, dict) else None
        if not isinstance(datacenters, list):
            raise error.QueryError("datacenter catalog is missing dataCenters")
        supported = set()
        for dc in datacenters:
            if (
                not isinstance(dc, dict)
                or not isinstance(dc.get("id"), str)
                or not dc["id"]
                or not isinstance(dc.get("networkVolumeTypes"), list)
                or any(
                    not isinstance(tier, str) or not tier
                    for tier in dc["networkVolumeTypes"]
                )
            ):
                raise error.QueryError(
                    "datacenter catalog has invalid networkVolumeTypes"
                )
            if dc["networkVolumeTypes"]:
                supported.add(dc["id"])
        return supported

    async def create_network_volume(
        self, name: str, size: int, data_center_id: str
    ) -> dict[str, Any]:
        payload = await self._request(
            "POST",
            "/v2/network-volumes",
            body={"name": name, "size": size, "dataCenter": data_center_id},
        )
        if payload is None:
            raise ValueError("Network volume creation returned no response")
        return payload

    async def list_registry_auths(self) -> list[dict[str, Any]]:
        payload = await self._request("GET", "/v2/registries")
        if payload is None:
            raise ValueError("Registry listing returned no response")
        return payload["registries"]

    async def create(self, body: Mapping[str, Any]) -> dict[str, Any]:
        payload = await self._request(
            "POST",
            _SANDBOX_PATH,
            body={key: value for key, value in body.items() if value is not None},
        )
        if payload is None:
            raise ValueError("Sandbox creation returned no snapshot")
        return payload

    async def list(
        self,
        *,
        state: str | None = None,
        labels: Mapping[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        params = []
        if state is not None:
            params.append(("state", state))
        if labels is not None:
            params.extend(("labels", f"{key}={value}") for key, value in labels.items())
        payload = await self._request("GET", _SANDBOX_PATH, params=params)
        if payload is None:
            raise ValueError("Sandbox listing returned no response")
        sandboxes = payload["sandboxes"]
        if not isinstance(sandboxes, list) or any(
            not isinstance(item, dict) for item in sandboxes
        ):
            raise ValueError("Sandbox listing must contain an array of objects")
        return sandboxes

    async def get(self, sandbox_id: str) -> dict[str, Any]:
        payload = await self._request("GET", _sandbox_path(sandbox_id))
        if payload is None:
            raise ValueError("Sandbox lookup returned no snapshot")
        return payload

    async def update(self, sandbox_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        payload = await self._request("PATCH", _sandbox_path(sandbox_id), body=body)
        if payload is None:
            raise ValueError("Sandbox update returned no snapshot")
        return payload

    async def extend(
        self, sandbox_id: str, max_lifetime_seconds: int
    ) -> dict[str, Any]:
        payload = await self._request(
            "POST",
            f"{_sandbox_path(sandbox_id)}/extend",
            body={"maxLifetimeSeconds": max_lifetime_seconds},
        )
        if payload is None:
            raise ValueError("Sandbox extension returned no snapshot")
        return payload

    async def terminate(self, sandbox_id: str) -> None:
        await self._request("DELETE", _sandbox_path(sandbox_id))

    async def exec(
        self,
        sandbox_id: str,
        command: Sequence[str],
        *,
        timeout_seconds: int | None = None,
        background: bool = False,
    ) -> dict[str, Any]:
        path = f"{_sandbox_path(sandbox_id)}/exec"
        body: dict[str, Any] = {"command": list(command)}
        if timeout_seconds is not None:
            body["timeoutSeconds"] = timeout_seconds
        if background:
            body["background"] = True
        payload = await self._request("POST", path, body=body)
        if payload is None or not isinstance(payload.get("output"), str):
            raise error.QueryError(
                "Sandbox execution response must contain a string 'output'",
                f"POST {path}",
            )
        return payload

    def logs(
        self,
        sandbox_id: str,
        *,
        source: str | None = None,
        tail: int | None = None,
        since: str | None = None,
        last_event_id: str | None = None,
    ) -> AsyncSandboxLogStream:
        params = [
            (key, str(value))
            for key, value in (("source", source), ("tail", tail), ("since", since))
            if value is not None
        ]
        stream = AsyncSandboxLogStream(
            self, f"{_sandbox_path(sandbox_id)}/logs", params, last_event_id
        )
        self._streams.add(stream)
        return stream

    async def close(self) -> None:
        """Close all active streams and the owned session; allow later reuse."""
        streams = tuple(self._streams)
        session, self._session = self._session, None
        # Dispose every response before the first await, including on cancellation.
        for stream in streams:
            stream._dispose()
            if stream._open_task is not None and not stream._open_task.done():
                stream._open_task.cancel()
        try:
            for stream in streams:
                await stream.aclose()
        finally:
            if session is not None:
                await session.close()
