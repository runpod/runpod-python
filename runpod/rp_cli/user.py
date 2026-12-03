"""account details and balance for the authenticated user."""

import click

from runpod.api.graphql import run_graphql_query
from runpod.rp_cli.api import api_errors
from runpod.rp_cli.output import json_option, print_fields, print_json

_USER_QUERY = """
query {
    myself {
        id
        email
        clientBalance
        currentSpendPerHr
        spendLimit
        notifyPodsStale
        notifyPodsGeneral
        notifyLowBalance
    }
}
"""
_BALANCE_KEYS = ("clientBalance", "currentSpendPerHr", "spendLimit")
_USER_KEYS = (
    "id",
    "email",
    *_BALANCE_KEYS,
    "notifyPodsStale",
    "notifyPodsGeneral",
    "notifyLowBalance",
)


def _money(value):
    if isinstance(value, bool) or (
        value is not None and not isinstance(value, (int, float))
    ):
        raise click.ClickException(
            "account balance response contains a non-numeric value"
        )
    return f"${value:.2f}" if value is not None else None


_BALANCE_FIELDS = [
    ("balance", lambda row: _money(row.get("clientBalance"))),
    ("spend per hour", lambda row: _money(row.get("currentSpendPerHr"))),
    ("spend limit", lambda row: _money(row.get("spendLimit"))),
]
_USER_FIELDS = [
    ("id", lambda row: row.get("id")),
    ("email", lambda row: row.get("email")),
    *_BALANCE_FIELDS,
    ("notify stale pods", lambda row: row.get("notifyPodsStale")),
    ("notify general pod events", lambda row: row.get("notifyPodsGeneral")),
    ("notify low balance", lambda row: row.get("notifyLowBalance")),
]


def _show_user(as_json, balance_only=False):
    with api_errors():
        record = (run_graphql_query(_USER_QUERY).get("data") or {}).get("myself")
    if not record:
        raise click.ClickException("account information is unavailable")
    keys = _BALANCE_KEYS if balance_only else _USER_KEYS
    record = {key: record.get(key) for key in keys}
    if as_json:
        print_json(record)
        return
    print_fields(record, _BALANCE_FIELDS if balance_only else _USER_FIELDS)


@click.group(invoke_without_command=True)
@json_option
@click.pass_context
def user(ctx, as_json):
    """Show account information and balance."""
    if ctx.invoked_subcommand is None:
        _show_user(as_json)


@user.command()
@json_option
@click.pass_context
def info(ctx, as_json):
    """Show account details, spending, and notification settings."""
    _show_user(as_json or ctx.parent.params.get("as_json", False))


@user.command()
@json_option
@click.pass_context
def balance(ctx, as_json):
    """Show the account balance, hourly spending, and spending limit."""
    _show_user(as_json or ctx.parent.params.get("as_json", False), balance_only=True)
