"""shared cursor pagination behavior for both REST transports."""

from unittest.mock import call, patch

import pytest
from requests import ConnectionError

from runpod.api.rest import (
    run_rest_paginated_request,
    run_rest_paginated_request_async,
)
from runpod.error import QueryError


@pytest.fixture(params=[False, True], ids=["sync", "async"])
def paginator(request):
    asynchronous = request.param
    target = "run_rest_request_async" if asynchronous else "run_rest_request"

    async def fetch():
        if asynchronous:
            return await run_rest_paginated_request_async(
                "/v2/items", "items", api_key="test-key", user_agent="test-agent"
            )
        return run_rest_paginated_request(
            "/v2/items", "items", api_key="test-key", user_agent="test-agent"
        )

    with patch(f"runpod.api.rest.{target}") as transport:
        yield fetch, transport


async def test_collects_pages_in_order(paginator):
    fetch, transport = paginator
    transport.side_effect = [
        {
            "items": [{"id": "one"}],
            "pagination": {"hasNextPage": True, "nextCursor": "next"},
        },
        {"items": [{"id": "two"}], "pagination": {"hasNextPage": False}},
    ]
    assert await fetch() == [{"id": "one"}, {"id": "two"}]
    assert [entry.kwargs["params"] for entry in transport.call_args_list] == [
        {},
        {"cursor": "next"},
    ]
    assert all(entry.args == ("GET", "/v2/items") for entry in transport.call_args_list)
    assert all(
        entry.kwargs["api_key"] == "test-key" for entry in transport.call_args_list
    )
    assert all(
        entry.kwargs["user_agent"] == "test-agent" for entry in transport.call_args_list
    )


async def test_empty_terminal_page(paginator):
    fetch, transport = paginator
    transport.return_value = {"items": [], "pagination": {"hasNextPage": False}}
    assert await fetch() == []
    transport.assert_called_once()


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        [],
        {"items": None},
        {"items": {}},
        {"items": [None]},
        {"items": []},
        {"items": [], "pagination": {"hasNextPage": "false"}},
    ],
)
async def test_invalid_response_raises_for_both_transports(data, paginator):
    fetch, transport = paginator
    transport.return_value = data
    with pytest.raises(QueryError, match="invalid items") as raised:
        await fetch()
    assert raised.value.query == "GET /v2/items"
    transport.assert_called_once()


@pytest.mark.parametrize("cursor", [None, "", 123, [], {}])
async def test_invalid_cursor_raises_for_both_transports(cursor, paginator):
    fetch, transport = paginator
    transport.return_value = {
        "items": [],
        "pagination": {"hasNextPage": True, "nextCursor": cursor},
    }
    with pytest.raises(QueryError, match="nextCursor"):
        await fetch()
    transport.assert_called_once()


@pytest.mark.parametrize("cursors", [["a", "a"], ["a", "b", "a"]])
async def test_cursor_cycles_raise_for_both_transports(cursors, paginator):
    fetch, transport = paginator
    transport.side_effect = [
        {"items": [], "pagination": {"hasNextPage": True, "nextCursor": cursor}}
        for cursor in cursors
    ]
    with pytest.raises(QueryError, match="repeated a cursor"):
        await fetch()
    assert transport.call_count == len(cursors)


def test_sync_preserves_filters_without_mutating_the_caller():
    params = {"source": "official"}
    with patch("runpod.api.rest.run_rest_request") as transport:
        transport.side_effect = [
            {"items": [], "pagination": {"hasNextPage": True, "nextCursor": "next"}},
            {"items": [], "pagination": {"hasNextPage": False}},
        ]
        assert (
            run_rest_paginated_request(
                "/v2/items",
                "items",
                params=params,
                api_key="test-key",
                user_agent="test-agent",
            )
            == []
        )
    assert params == {"source": "official"}
    assert transport.call_args_list == [
        call(
            "GET",
            "/v2/items",
            params={"source": "official"},
            api_key="test-key",
            user_agent="test-agent",
        ),
        call(
            "GET",
            "/v2/items",
            params={"source": "official", "cursor": "next"},
            api_key="test-key",
            user_agent="test-agent",
        ),
    ]


def test_sync_preserves_transport_failure_behavior():
    with patch(
        "runpod.api.rest.run_rest_request", side_effect=ConnectionError("offline")
    ) as transport:
        with pytest.raises(ConnectionError, match="offline"):
            run_rest_paginated_request("/v2/items", "items")
    transport.assert_called_once()
