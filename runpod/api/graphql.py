"""
Runpod | API Wrapper | GraphQL
"""

import json
import os
from typing import Any

from runpod import error
from runpod.api._session import shared_requests_session
from runpod.user_agent import USER_AGENT

HTTP_STATUS_UNAUTHORIZED = 401


def _graphql_url() -> str:
    api_url_base = os.environ.get("RUNPOD_API_BASE_URL", "https://api.runpod.io")
    return f"{api_url_base}/graphql"


def _resolve_api_key(api_key: str | None) -> str:
    from runpod import api_key as global_api_key  # pylint: disable=import-outside-toplevel, cyclic-import

    effective_api_key = api_key or global_api_key
    if not effective_api_key:
        raise error.AuthenticationError("No API key provided")
    return effective_api_key


def _build_headers(api_key: str | None, user_agent: str = USER_AGENT) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": user_agent,
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _build_payload(query: str, variables: dict[str, Any] | None) -> dict[str, Any]:
    payload: dict[str, Any] = {"query": query}
    if variables:
        payload["variables"] = variables
    return payload


def _check_response(response_json: dict[str, Any], query: str) -> dict[str, Any]:
    if "errors" in response_json:
        errors = response_json["errors"]
        raise error.QueryError(errors[0]["message"], query, errors=errors)
    return response_json


def run_graphql_query(
    query: str,
    api_key: str | None = None,
    variables: dict[str, Any] | None = None,
    user_agent: str = USER_AGENT,
) -> dict[str, Any]:
    """
    Run a GraphQL query with optional API key override.

    Args:
        query: The GraphQL query to execute.
        api_key: Optional API key to use for this query.
        variables: Optional GraphQL variables to send with the query.
        user_agent: User-Agent header for this query.
    """
    effective_api_key = _resolve_api_key(api_key)

    response = shared_requests_session().post(
        _graphql_url(),
        headers=_build_headers(effective_api_key, user_agent),
        data=json.dumps(_build_payload(query, variables)),
        timeout=30,
    )

    if response.status_code == HTTP_STATUS_UNAUTHORIZED:
        raise error.AuthenticationError(
            "Unauthorized request, please check your API key."
        )

    return _check_response(response.json(), query)


async def run_graphql_query_async(
    query: str,
    api_key: str | None = None,
    variables: dict[str, Any] | None = None,
    timeout: float = 60.0,
    anonymous: bool = False,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    Async variant of run_graphql_query, sharing the same url, headers,
    auth resolution, and error handling.

    Args:
        query: The GraphQL query to execute.
        api_key: Optional API key to use for this query.
        variables: Optional GraphQL variables to send with the query.
        timeout: Total request timeout in seconds.
        anonymous: Send the request without credentials even when a key
            is available. Login creates its auth request this way so a
            stale stored key cannot fail the request.
    """
    import aiohttp  # pylint: disable=import-outside-toplevel

    from runpod._loop_session import get_session  # pylint: disable=import-outside-toplevel

    effective_api_key = None if anonymous else _resolve_api_key(api_key)

    client_timeout = aiohttp.ClientTimeout(total=timeout)
    session = await get_session()
    async with session.post(
        _graphql_url(),
        headers={**_build_headers(effective_api_key), **(headers or {})},
        json=_build_payload(query, variables),
        timeout=client_timeout,
    ) as response:
        if response.status == HTTP_STATUS_UNAUTHORIZED:
            raise error.AuthenticationError(
                "Unauthorized request, please check your API key."
            )
        response_json = await response.json()

    return _check_response(response_json, query)
