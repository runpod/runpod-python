"""Runpod REST API transport."""

import asyncio
import json as json_module
import os
import time
from collections.abc import Mapping
from concurrent.futures import Future
from contextlib import nullcontext
from typing import Any

import aiohttp

from runpod import error
from runpod.loop_session import get_session
from runpod.user_agent import USER_AGENT

from ._rate_limit import _RetryBudget, _validate_retry_options, rate_limits
from ._session import shared_requests_session

HTTP_STATUS_NO_CONTENT = 204
HTTP_STATUS_BAD_REQUEST = 400
HTTP_STATUS_UNAUTHORIZED = 401
HTTP_STATUS_NOT_FOUND = 404

# aiohttp replays these after a dropped connection, and a replayed mutation may
# be applied twice. They run on a dedicated session with replay disabled so the
# shared session keeps aiohttp's recovery from stale keep-alive connections.
REPLAY_UNSAFE_METHODS = frozenset({"PUT", "DELETE"})


def _resolve_api_key(api_key: str | None) -> str:
    from runpod import (  # pylint: disable=import-outside-toplevel,cyclic-import
        api_key as global_api_key,
    )

    effective_api_key = api_key or global_api_key
    if not effective_api_key:
        raise error.AuthenticationError("No API key provided")
    return effective_api_key


def _build_url(path: str) -> str:
    api_url_base = os.environ.get("RUNPOD_API_BASE_URL", "https://api.runpod.io")
    return f"{api_url_base.rstrip('/')}/{path.lstrip('/')}"


def _build_headers(api_key: str) -> dict[str, str]:
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {api_key}",
    }


def _raise_for_error(
    status_code: int,
    method: str,
    path: str,
    text: str = "",
    retry_after: float | None = None,
) -> None:
    if status_code == HTTP_STATUS_UNAUTHORIZED:
        raise error.AuthenticationError(
            "Unauthorized request, please check your API key."
        )

    if status_code < HTTP_STATUS_BAD_REQUEST:
        return

    try:
        payload = json_module.loads(text)
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    message = payload.get("detail") or payload.get("title")
    if not message:
        message = text or f"Request failed with status {status_code}"

    if status_code == 429:
        raise error.RateLimitError(
            str(message),
            f"{method.upper()} {path}",
            retry_after=retry_after or 0.0,
            errors=payload.get("errors"),
        )

    raise error.QueryError(
        str(message),
        f"{method.upper()} {path}",
        status_code=status_code,
        errors=payload.get("errors"),
    )


def run_rest_request(
    method: str,
    path: str,
    *,
    api_key: str | None = None,
    params: Mapping[str, Any] | None = None,
    json: Mapping[str, Any] | None = None,
    timeout: float = 30,
    max_retries: int = 3,
    max_rate_limit_wait: float = 60,
    user_agent: str = USER_AGENT,
) -> dict[str, Any] | None:
    """Send a REST request with bounded 429 retries and shared quota waits.

    ``timeout`` applies to each HTTP attempt. ``max_rate_limit_wait`` bounds
    cumulative quota sleeps in seconds; ``max_retries`` counts 429 retries.
    Network failures and other HTTP errors are not retried here, but aiohttp
    itself resends a GET, HEAD or OPTIONS once when a reused pooled connection
    turns out to be dropped. That transport replay happens inside one attempt
    and is not counted by ``max_retries``, so the server can see the request
    twice even with ``max_retries=0``. PUT and DELETE run with replay disabled;
    aiohttp never replays POST or PATCH.
    """
    _validate_retry_options(max_retries, max_rate_limit_wait)
    key = _resolve_api_key(api_key)
    url = _build_url(path)
    headers = _build_headers(key)
    headers["User-Agent"] = user_agent
    budget = _RetryBudget(max_retries, max_rate_limit_wait, f"{method.upper()} {path}")
    with rate_limits.bucket(url, key) as bucket:
        for attempt in range(max_retries + 1):
            while wait := bucket.acquire(budget):
                if isinstance(wait, Future):
                    wait.result()
                else:
                    time.sleep(wait)
            try:
                started_at = time.monotonic()
                response = shared_requests_session().request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json,
                    timeout=timeout,
                )
                try:
                    retry_after = bucket.update(
                        response.status_code,
                        response.headers,
                        attempt,
                        started_at=started_at,
                    )
                    if budget.can_retry(attempt, retry_after):
                        continue
                    if response.status_code >= HTTP_STATUS_BAD_REQUEST:
                        _raise_for_error(
                            response.status_code,
                            method,
                            path,
                            response.text,
                            retry_after,
                        )
                    if (
                        response.status_code == HTTP_STATUS_NO_CONTENT
                        or not response.content
                    ):
                        return None
                    return response.json()
                finally:
                    response.close()
            finally:
                bucket.release()


async def run_rest_request_async(
    method: str,
    path: str,
    *,
    api_key: str | None = None,
    params: Mapping[str, Any] | None = None,
    json: Mapping[str, Any] | None = None,
    timeout: float = 30,
    max_retries: int = 3,
    max_rate_limit_wait: float = 60,
    session: aiohttp.ClientSession | None = None,
    user_agent: str = USER_AGENT,
) -> dict[str, Any] | None:
    """Send a REST request with cancellable quota waits and bounded 429 retries.

    ``timeout`` applies to each HTTP attempt. ``max_rate_limit_wait`` bounds
    cumulative quota sleeps in seconds; ``max_retries`` counts 429 retries.
    Network failures and other HTTP errors are not retried here, but aiohttp
    itself resends a GET, HEAD or OPTIONS once when a reused pooled connection
    turns out to be dropped. That transport replay happens inside one attempt
    and is not counted by ``max_retries``, so the server can see the request
    twice even with ``max_retries=0``. PUT and DELETE run with replay disabled;
    aiohttp never replays POST or PATCH.
    """
    _validate_retry_options(max_retries, max_rate_limit_wait)
    key = _resolve_api_key(api_key)
    url = _build_url(path)
    headers = _build_headers(key)
    headers["User-Agent"] = user_agent
    budget = _RetryBudget(max_retries, max_rate_limit_wait, f"{method.upper()} {path}")
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    replay_unsafe = method.upper() in REPLAY_UNSAFE_METHODS
    if session is not None:
        context = nullcontext(session)
    elif replay_unsafe:
        context = aiohttp.ClientSession()
    else:
        context = nullcontext(await get_session())
    async with context as session:
        if replay_unsafe:
            session._retry_connection = False  # pylint: disable=protected-access
        with rate_limits.bucket(url, key) as bucket:
            for attempt in range(max_retries + 1):
                while wait := bucket.acquire(budget):
                    if isinstance(wait, Future):
                        await asyncio.wrap_future(wait)
                    else:
                        await asyncio.sleep(wait)
                try:
                    started_at = time.monotonic()
                    async with session.request(
                        method,
                        url,
                        headers=headers,
                        params=params,
                        json=json,
                        timeout=client_timeout,
                    ) as response:
                        retry_after = bucket.update(
                            response.status,
                            response.headers,
                            attempt,
                            started_at=started_at,
                        )
                        if budget.can_retry(attempt, retry_after):
                            continue
                        if response.status >= HTTP_STATUS_BAD_REQUEST:
                            text = (
                                ""
                                if response.status == HTTP_STATUS_UNAUTHORIZED
                                else await response.text(errors="replace")
                            )
                            _raise_for_error(
                                response.status, method, path, text, retry_after
                            )
                        if (
                            response.status == HTTP_STATUS_NO_CONTENT
                            or not await response.read()
                        ):
                            return None
                        return await response.json(content_type=None)
                finally:
                    bucket.release()


class _CursorPagination:
    def __init__(
        self,
        path: str,
        collection: str,
        params: Mapping[str, Any] | None = None,
    ):
        self.params = dict(params or {})
        self.records: list[dict[str, Any]] = []
        self._collection = collection
        self._query = f"GET {path}"
        self._seen_cursors: set[str] = set()

    def add_page(self, data: Any) -> bool:
        page = data.get(self._collection) if isinstance(data, dict) else None
        if not isinstance(page, list) or any(
            not isinstance(record, dict) for record in page
        ):
            raise error.QueryError(
                f"invalid {self._collection} list response", self._query
            )
        pagination = data.get("pagination")
        if not isinstance(pagination, dict) or not isinstance(
            pagination.get("hasNextPage"), bool
        ):
            raise error.QueryError(
                f"invalid {self._collection} pagination response", self._query
            )
        self.records.extend(page)
        if not pagination["hasNextPage"]:
            return False
        cursor = pagination.get("nextCursor")
        if not isinstance(cursor, str) or not cursor:
            raise error.QueryError(
                f"{self._collection} pagination is missing a valid nextCursor",
                self._query,
            )
        if cursor in self._seen_cursors:
            raise error.QueryError(
                f"{self._collection} pagination repeated a cursor", self._query
            )
        self._seen_cursors.add(cursor)
        self.params = {**self.params, "cursor": cursor}
        return True


def run_rest_paginated_request(
    path: str,
    collection: str,
    *,
    api_key: str | None = None,
    params: Mapping[str, Any] | None = None,
    user_agent: str = USER_AGENT,
) -> list[dict[str, Any]]:
    """read all cursor pages with the synchronous REST transport."""
    pagination = _CursorPagination(path, collection, params)
    while True:
        data = run_rest_request(
            "GET",
            path,
            api_key=api_key,
            params=pagination.params,
            user_agent=user_agent,
        )
        if not pagination.add_page(data):
            return pagination.records


async def run_rest_paginated_request_async(
    path: str,
    collection: str,
    *,
    api_key: str | None = None,
    user_agent: str = USER_AGENT,
) -> list[dict[str, Any]]:
    """read all cursor pages over the shared session, four attempts per page.

    Each attempt is one ``run_rest_request_async`` call. Within an attempt,
    aiohttp may already have resent the GET once on a dropped pooled
    connection, so one page can reach the server more than four times.
    """
    pagination = _CursorPagination(path, collection)
    session = await get_session()
    while True:
        for attempt in range(4):
            try:
                data = await run_rest_request_async(
                    "GET",
                    path,
                    api_key=api_key,
                    params=pagination.params,
                    session=session,
                    user_agent=user_agent,
                )
                break
            except (TimeoutError, aiohttp.ClientError, OSError):
                if attempt == 3:
                    raise
                await asyncio.sleep(2**attempt)
        if not pagination.add_page(data):
            return pagination.records
