"""data center locations and GPU availability."""

import click

from runpod.api.graphql import run_graphql_query
from runpod.rp_cli.api import api_errors
from runpod.rp_cli.output import json_option, print_json, print_table

_DATACENTERS_QUERY = """
query {
    dataCenters {
        id
        name
        location
        gpuAvailability {
            gpuTypeId
            displayName
            stockStatus
        }
    }
}
"""


def _availability(row):
    return ", ".join(
        f"{gpu.get('displayName') or gpu.get('gpuTypeId') or '-'} "
        f"({gpu.get('stockStatus') or '-'})"
        for gpu in row.get("gpuAvailability") or []
    )


_COLUMNS = [
    ("ID", lambda row: row.get("id")),
    ("NAME", lambda row: row.get("name")),
    ("LOCATION", lambda row: row.get("location")),
    ("GPU AVAILABILITY", _availability),
]


@click.group()
def datacenter():
    """Browse data center locations and GPU availability."""


@datacenter.command("list")
@json_option
def list_datacenters(as_json):
    """List data centers and their GPU stock."""
    with api_errors():
        data = run_graphql_query(_DATACENTERS_QUERY).get("data") or {}
    if "dataCenters" not in data:
        raise click.ClickException("data center information is unavailable")
    rows = data["dataCenters"] or []
    if as_json:
        print_json(rows)
        return
    print_table(rows, _COLUMNS, "no data centers found")
