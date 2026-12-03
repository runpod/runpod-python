"""tests for malformed responses in template and account commands."""

import json
from unittest.mock import call, patch

import pytest
from click.testing import CliRunner

from runpod.rp_cli.datacenter import datacenter
from runpod.rp_cli.template import template
from runpod.rp_cli.user import user


@pytest.mark.parametrize("cursor", [None, "", 123, [], {}])
def test_catalog_requires_valid_next_cursor(cursor):
    with patch("runpod.rp_cli.api.run_rest_request") as request:
        request.side_effect = [
            {
                "templates": [],
                "pagination": {"hasNextPage": True, "nextCursor": cursor},
            },
            AssertionError("unexpected second request"),
        ]
        result = CliRunner().invoke(template, ["list", "--type", "official"])
    assert result.exit_code == 1
    assert "Error: templates pagination is missing a valid nextCursor" in result.output
    assert request.call_count == 1


def test_catalog_rejects_missing_next_cursor():
    with patch("runpod.rp_cli.api.run_rest_request") as request:
        request.return_value = {"templates": [], "pagination": {"hasNextPage": True}}
        result = CliRunner().invoke(template, ["list", "--type", "official"])
    assert result.exit_code == 1
    assert "Error: templates pagination is missing a valid nextCursor" in result.output
    request.assert_called_once()


@pytest.mark.parametrize("cursors", [["a", "a"], ["a", "b", "a"]])
def test_catalog_rejects_cursor_cycles(cursors):
    with patch("runpod.rp_cli.api.run_rest_request") as request:
        request.side_effect = [
            {"templates": [], "pagination": {"hasNextPage": True, "nextCursor": cursor}}
            for cursor in cursors
        ] + [AssertionError("unexpected extra request")]
        result = CliRunner().invoke(template, ["list", "--type", "official"])
    assert result.exit_code == 1
    assert "Error: templates pagination repeated a cursor" in result.output
    assert request.call_count == len(cursors)


def test_catalog_pagination_keeps_source_and_page_specific_cursor():
    with patch("runpod.rp_cli.api.run_rest_request") as request:
        request.side_effect = [
            {
                "templates": [{"id": "one"}],
                "pagination": {"hasNextPage": True, "nextCursor": "next"},
            },
            {"templates": [{"id": "two"}], "pagination": {"hasNextPage": False}},
        ]
        result = CliRunner().invoke(template, ["list", "--type", "official", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [{"id": "one"}, {"id": "two"}]
    assert request.call_args_list == [
        call("GET", "/v2/catalog/templates", params={"source": "official"}),
        call(
            "GET",
            "/v2/catalog/templates",
            params={"source": "official", "cursor": "next"},
        ),
    ]


@pytest.mark.parametrize("fields", [{"name": None, "image": None}, {}])
@pytest.mark.parametrize("term, matches", [("tpl", True), ("missing", False)])
def test_template_search_handles_nullable_fields(fields, term, matches):
    record = {"id": "tpl1", **fields}
    with patch("runpod.rp_cli.template.list_all", return_value=[record]):
        result = CliRunner().invoke(template, ["list", "--search", term, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == ([record] if matches else [])


@pytest.mark.parametrize("record", [None, {}])
@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize(
    "args",
    [
        ["get", "tpl1"],
        ["create", "--name", "worker", "--image", "image"],
        ["update", "tpl1", "--name", "worker"],
    ],
)
def test_template_requires_response_record(record, as_json, args):
    with patch("runpod.rp_cli.template.run_rest_request", return_value=record):
        result = CliRunner().invoke(template, args + (["--json"] if as_json else []))
    assert result.exit_code == 1
    assert "Error: template information is unavailable" in result.output


def test_template_update_requires_current_record_before_merging():
    with patch("runpod.rp_cli.template.run_rest_request", return_value=None) as request:
        result = CliRunner().invoke(
            template, ["update", "tpl1", "--env", "MODEL=large"]
        )
    assert result.exit_code == 1
    assert "Error: template information is unavailable" in result.output
    request.assert_called_once_with("GET", "/v2/templates/tpl1")


@pytest.mark.parametrize(
    "response", [{}, {"message": "upstream unavailable"}, {"data": None}, {"data": {}}]
)
@pytest.mark.parametrize("args", [[], ["info", "--json"], ["balance"]])
def test_user_requires_account_envelope(response, args):
    with patch("runpod.rp_cli.user.run_graphql_query", return_value=response):
        result = CliRunner().invoke(user, args)
    assert result.exit_code == 1
    assert "Error: account information is unavailable" in result.output


@pytest.mark.parametrize("value", ["invalid", "25.50", [], {}])
@pytest.mark.parametrize("key", ["clientBalance", "currentSpendPerHr", "spendLimit"])
def test_user_rejects_nonnumeric_money(value, key):
    with patch(
        "runpod.rp_cli.user.run_graphql_query",
        return_value={"data": {"myself": {"id": "user", key: value}}},
    ):
        result = CliRunner().invoke(user, ["balance"])
    assert result.exit_code == 1
    assert (
        "Error: account balance response contains a non-numeric value" in result.output
    )


@pytest.mark.parametrize(
    "response", [{}, {"message": "upstream unavailable"}, {"data": None}, {"data": {}}]
)
@pytest.mark.parametrize("as_json", [False, True])
def test_datacenter_requires_response_envelope(response, as_json):
    with patch("runpod.rp_cli.datacenter.run_graphql_query", return_value=response):
        result = CliRunner().invoke(
            datacenter, ["list"] + (["--json"] if as_json else [])
        )
    assert result.exit_code == 1
    assert "Error: data center information is unavailable" in result.output
