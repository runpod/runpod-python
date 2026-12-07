"""pagination and error reporting for rest-backed cli commands."""

from contextlib import contextmanager

import click
from requests import RequestException

from runpod import error
from runpod.api.rest import run_rest_paginated_request
from runpod.cli.compute import ResolutionError


def list_all(path: str, collection: str, params: dict | None = None) -> list[dict]:
    return run_rest_paginated_request(path, collection, params=params)


@contextmanager
def api_errors():
    try:
        yield
    except (error.RunPodError, ResolutionError, RequestException, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
