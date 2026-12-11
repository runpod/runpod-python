"""tests for account details and balance commands."""

import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from requests import Timeout

from runpod import error
from runpod.rp_cli.user import user

ACCOUNT = {
    "id": "user-123",
    "email": "person@example.com",
    "clientBalance": 25.5,
    "currentSpendPerHr": 0.1234,
    "spendLimit": 100,
    "notifyPodsStale": True,
    "notifyPodsGeneral": False,
    "notifyLowBalance": True,
}


@pytest.fixture(autouse=True)
def isolated_requests():
    with patch(
        "requests.sessions.Session.request",
        side_effect=AssertionError("unexpected external request"),
    ):
        yield


@pytest.fixture
def query():
    with patch(
        "runpod.rp_cli.user.run_graphql_query",
        return_value={"data": {"myself": ACCOUNT}},
    ) as mocked:
        yield mocked


@pytest.mark.parametrize("args", [[], ["info"]])
def test_account_fields_render(args, query):
    result = CliRunner().invoke(user, args)
    assert result.exit_code == 0, result.output
    for value in ["user-123", "person@example.com", "$25.50", "$0.12", "$100.00"]:
        assert value in result.output
    lines = result.output.splitlines()
    assert any("notify stale pods" in line and "yes" in line for line in lines)
    assert any("notify general pod events" in line and "no" in line for line in lines)
    assert any("notify low balance" in line and "yes" in line for line in lines)
    query.assert_called_once()


@pytest.mark.parametrize("args", [["--json"], ["info", "--json"], ["--json", "info"]])
def test_account_json_and_query_contract(args, query):
    result = CliRunner().invoke(user, args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == ACCOUNT
    query.assert_called_once()
    assert query.call_args.kwargs == {}
    assert (
        query.call_args.args[0].split()
        == (
            "query { myself { id email clientBalance currentSpendPerHr spendLimit "
            "notifyPodsStale notifyPodsGeneral notifyLowBalance } }"
        ).split()
    )


@pytest.mark.parametrize("args", [["balance", "--json"], ["--json", "balance"]])
def test_balance_json_preserves_precision(args, query):
    result = CliRunner().invoke(user, args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "clientBalance": 25.5,
        "currentSpendPerHr": 0.1234,
        "spendLimit": 100,
    }
    query.assert_called_once()


def test_balance_rendering(query):
    result = CliRunner().invoke(user, ["balance"])
    assert result.exit_code == 0, result.output
    for value in [
        "balance",
        "spend per hour",
        "spend limit",
        "$25.50",
        "$0.12",
        "$100.00",
    ]:
        assert value in result.output
    assert "person@example.com" not in result.output
    assert "notify" not in result.output
    query.assert_called_once()


@pytest.mark.parametrize(
    "value, expected", [(0, "$0.00"), (-2.5, "$-2.50"), (None, "-")]
)
def test_balance_zero_negative_and_null(value, expected, query):
    query.return_value = {"data": {"myself": {**ACCOUNT, "clientBalance": value}}}
    result = CliRunner().invoke(user, ["balance"])
    assert result.exit_code == 0, result.output
    assert expected in result.output.splitlines()[0]


@pytest.mark.parametrize("args", [[], ["--json"], ["info"], ["balance", "--json"]])
@pytest.mark.parametrize("record", [None, {}])
def test_missing_account_is_an_error(args, record, query):
    query.return_value = {"data": {"myself": record}}
    result = CliRunner().invoke(user, args)
    assert result.exit_code == 1
    assert "Error: account information is unavailable" in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("args", [[], ["info", "--json"], ["balance", "--json"]])
@pytest.mark.parametrize(
    "failure",
    [
        error.AuthenticationError("No API key provided"),
        error.QueryError("permission denied", "private query"),
        Timeout("request timed out"),
    ],
)
def test_api_errors_have_clean_exit(args, failure, query):
    query.side_effect = failure
    result = CliRunner().invoke(user, args)
    assert result.exit_code == 1
    assert f"Error: {failure}" in result.output
    assert "private query" not in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("args", [[], ["--json"], ["balance", "--json"]])
def test_account_output_only_contains_requested_fields(args, query):
    query.return_value = {
        "data": {"myself": {**ACCOUNT, "apiKey": "test-secret-must-not-print"}}
    }
    result = CliRunner().invoke(user, args)
    assert result.exit_code == 0, result.output
    assert "test-secret-must-not-print" not in result.output
    assert "apiKey" not in result.output


@pytest.mark.parametrize(
    "args", [["--help"], ["info", "--help"], ["balance", "--help"]]
)
def test_help_does_not_query(args, query):
    result = CliRunner().invoke(user, args)
    assert result.exit_code == 0, result.output
    assert "--json" in result.output
    query.assert_not_called()


def test_unknown_subcommand_does_not_query(query):
    result = CliRunner().invoke(user, ["unknown"])
    assert result.exit_code == 2
    query.assert_not_called()


@pytest.mark.parametrize("alias", ["user", "account", "me"])
@pytest.mark.parametrize(
    "args", [[], ["--json"], ["info", "--json"], ["balance", "--json"]]
)
def test_root_account_aliases(alias, args, query):
    from runpod.rp_cli.main import cli

    with patch("runpod.rp_cli.update.start_background_check"):
        result = CliRunner().invoke(cli, [alias, *args])
    assert result.exit_code == 0, result.output
    query.assert_called_once()
    if "--json" in args:
        expected = ACCOUNT
        if "balance" in args:
            expected = {
                key: ACCOUNT[key]
                for key in ("clientBalance", "currentSpendPerHr", "spendLimit")
            }
        assert json.loads(result.output) == expected
    else:
        assert ACCOUNT["email"] in result.output
