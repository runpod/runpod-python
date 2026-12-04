"""tests for data center listing and GPU availability."""

import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from requests import Timeout

from runpod import error
from runpod.rp_cli.datacenter import datacenter

DATA_CENTERS = [
    {
        "id": "US-TX-3",
        "name": "Texas",
        "location": "United States",
        "gpuAvailability": [
            {
                "gpuTypeId": "NVIDIA H100 80GB HBM3",
                "displayName": "H100 SXM",
                "stockStatus": "High",
            },
            {
                "gpuTypeId": "NVIDIA GeForce RTX 4090",
                "displayName": "RTX 4090",
                "stockStatus": "Low",
            },
        ],
    },
    {
        "id": "EU-RO-1",
        "name": "Romania",
        "location": "Europe",
        "gpuAvailability": [],
    },
]


@pytest.fixture(autouse=True)
def isolated_requests(monkeypatch):
    from runpod.rp_cli import console as ui

    monkeypatch.setattr(ui.console, "_width", 200)
    with patch(
        "requests.sessions.Session.request",
        side_effect=AssertionError("unexpected external request"),
    ):
        yield


@pytest.fixture
def query():
    with patch(
        "runpod.rp_cli.datacenter.run_graphql_query",
        return_value={"data": {"dataCenters": DATA_CENTERS}},
    ) as mocked:
        yield mocked


def test_list_json_and_query_contract(query):
    result = CliRunner().invoke(datacenter, ["list", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == DATA_CENTERS
    query.assert_called_once()
    assert query.call_args.kwargs == {}
    assert (
        query.call_args.args[0].split()
        == (
            "query { dataCenters { id name location "
            "gpuAvailability { gpuTypeId displayName stockStatus } } }"
        ).split()
    )


def test_list_table(query):
    result = CliRunner().invoke(datacenter, ["list"])
    assert result.exit_code == 0, result.output
    for value in [
        "ID",
        "NAME",
        "LOCATION",
        "GPU AVAILABILITY",
        "US-TX-3",
        "Texas",
        "United States",
        "H100 SXM (High)",
        "RTX 4090 (Low)",
        "EU-RO-1",
        "Romania",
        "Europe",
    ]:
        assert value in result.output
    assert any("EU-RO-1" in line and "-" in line for line in result.output.splitlines())
    query.assert_called_once()


@pytest.mark.parametrize("rows", [[], None])
@pytest.mark.parametrize("as_json", [False, True])
def test_empty_list(rows, as_json, query):
    query.return_value = {"data": {"dataCenters": rows}}
    result = CliRunner().invoke(datacenter, ["list"] + (["--json"] if as_json else []))
    assert result.exit_code == 0, result.output
    if as_json:
        assert json.loads(result.output) == []
    else:
        assert "no data centers found" in result.output


@pytest.mark.parametrize("availability", [None, [], [{"gpuTypeId": "gpu-123"}]])
def test_nullable_fields_and_gpu_name_fallback(availability, query):
    query.return_value = {
        "data": {"dataCenters": [{"id": "test-dc", "gpuAvailability": availability}]}
    }
    result = CliRunner().invoke(datacenter, ["list"])
    assert result.exit_code == 0, result.output
    assert "test-dc" in result.output
    assert "-" in result.output
    if availability:
        assert "gpu-123 (-)" in result.output


def test_table_escapes_markup(query):
    query.return_value = {
        "data": {
            "dataCenters": [
                {
                    "id": "test-dc",
                    "name": "[red]literal[/red]",
                    "location": "[bold]Earth",
                }
            ]
        }
    }
    result = CliRunner().invoke(datacenter, ["list"])
    assert result.exit_code == 0, result.output
    assert "[red]literal[/red]" in result.output
    assert "[bold]Earth" in result.output


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize(
    "failure",
    [
        error.AuthenticationError("No API key provided"),
        error.QueryError("permission denied", "private query"),
        Timeout("request timed out"),
    ],
)
def test_api_errors_have_clean_exit(as_json, failure, query):
    query.side_effect = failure
    result = CliRunner().invoke(datacenter, ["list"] + (["--json"] if as_json else []))
    assert result.exit_code == 1
    assert f"Error: {failure}" in result.output
    assert "private query" not in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("args", [["--help"], ["list", "--help"]])
def test_help_does_not_query(args, query):
    result = CliRunner().invoke(datacenter, args)
    assert result.exit_code == 0, result.output
    query.assert_not_called()


def test_unknown_option_does_not_query(query):
    result = CliRunner().invoke(datacenter, ["list", "--region", "us"])
    assert result.exit_code == 2
    query.assert_not_called()


def test_root_datacenter_command(query):
    from runpod.rp_cli.main import cli

    with patch("runpod.rp_cli.update.start_background_check"):
        result = CliRunner().invoke(cli, ["datacenter", "list", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == DATA_CENTERS
    query.assert_called_once()
