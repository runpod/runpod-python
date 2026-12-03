"""pagination and error reporting for rest-backed cli commands."""

from contextlib import contextmanager

import click
from requests import RequestException

from runpod import error
from runpod.api.rest import run_rest_request
from runpod.rp_cli.compute import ResolutionError


def list_all(path: str, collection: str, params: dict | None = None) -> list[dict]:
    query = dict(params or {})
    records = []
    seen_cursors = set()
    while True:
        page = run_rest_request("GET", path, params=query)
        records.extend(page[collection])
        pagination = page["pagination"]
        if not pagination["hasNextPage"]:
            return records
        cursor = pagination.get("nextCursor")
        if not isinstance(cursor, str) or not cursor:
            raise error.QueryError(
                f"{collection} pagination is missing a valid nextCursor",
                f"GET {path}",
            )
        if cursor in seen_cursors:
            raise error.QueryError(
                f"{collection} pagination repeated a cursor", f"GET {path}"
            )
        seen_cursors.add(cursor)
        query = {**query, "cursor": cursor}


@contextmanager
def api_errors():
    try:
        yield
    except (error.RunPodError, ResolutionError, RequestException) as exc:
        raise click.ClickException(str(exc)) from exc
