"""sanitized diagnostics for apps http responses."""

import asyncio
import html
import json
from typing import TYPE_CHECKING
from urllib.parse import quote, quote_plus

from ..._lazy import LazyModule
from ..errors import AppHTTPError, JobStatusError, sanitize_url

if TYPE_CHECKING:
    from aiohttp import ClientResponse

# deferred: aiohttp is only needed once a request is made
aiohttp = LazyModule("aiohttp")

BODY_READ_LIMIT = 65536
BODY_EXCERPT_LIMIT = 1024


async def raise_for_status(
    response: "ClientResponse", *, job_id: str | None = None
) -> None:
    if response.status < 400:
        return

    secrets = set()
    for item in (*response.history, response):
        url = item.request_info.real_url
        for name, value in url.query.items():
            if name.lower() == "sig" or any(
                word in name.lower()
                for word in (
                    "token",
                    "key",
                    "signature",
                    "credential",
                    "password",
                    "secret",
                    "authorization",
                )
            ):
                secrets.add(value)
        secrets.update(value for value in (url.user, url.password) if value)
        for name, value in item.request_info.headers.items():
            if any(
                word in name.lower()
                for word in ("authorization", "cookie", "key", "token", "secret")
            ):
                secrets.add(value)
                if name.lower() in ("authorization", "proxy-authorization"):
                    secrets.add(value.partition(" ")[2])
                if name.lower() == "cookie":
                    secrets.update(
                        part.partition("=")[2].strip() for part in value.split(";")
                    )

    sensitive = set()
    for value in secrets:
        if value:
            sensitive.update(
                (
                    value,
                    quote(value, safe=""),
                    quote_plus(value),
                    html.escape(value),
                    json.dumps(value)[1:-1],
                )
            )

    try:
        try:
            data = await response.content.readexactly(BODY_READ_LIMIT + 1)
        except asyncio.IncompleteReadError as exc:
            data = exc.partial
        body = data.decode("utf-8", errors="replace")
    except (TimeoutError, aiohttp.ClientError):
        body = "[response body unavailable]"

    truncated = len(body) > BODY_EXCERPT_LIMIT
    body = body[:BODY_EXCERPT_LIMIT]
    url = sanitize_url(response.url)
    for value in sorted(sensitive, key=len, reverse=True):
        url = url.replace(value, "[redacted]")
        body = body.replace(value, "[redacted]")
        if truncated:
            for length in range(min(len(value) - 1, len(body)), 0, -1):
                if body.endswith(value[:length]):
                    body = body[:-length] + "[redacted]"
                    break
    body = body[:BODY_EXCERPT_LIMIT]
    if truncated:
        body = body[: BODY_EXCERPT_LIMIT - 3] + "..."

    if job_id is not None:
        raise JobStatusError(
            job_id, response.status, response.method, url, body
        ) from None
    raise AppHTTPError(response.method, url, response.status, body) from None
