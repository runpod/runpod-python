"""manage reusable pod and serverless container templates."""

import click
from rich.markup import escape

from runpod.api.ctl_commands import _path_segment
from runpod.api.rest import run_rest_request
from runpod.rp_cli import console as ui
from runpod.rp_cli.api import api_errors, list_all
from runpod.rp_cli.options import DEFAULT_MOUNT_PATH, container_fields
from runpod.rp_cli.output import (
    completer,
    confirm,
    json_option,
    pick,
    print_fields,
    print_json,
    print_table,
)


def _validate_record(record, required_fields):
    if not isinstance(record, dict) or not record:
        raise click.ClickException("template information is unavailable")
    if any(key not in record for key in required_fields):
        raise click.ClickException("template response is missing required fields")


def _choices():
    rows = list_all("/v2/templates", "templates")
    for row in rows:
        _validate_record(row, ("id",))
    return [(row["id"], row.get("name") or row["id"]) for row in rows]


complete_template = completer(_choices)


def _show(record, as_json):
    _validate_record(record, ("id", "name", "image", "disk"))
    if as_json:
        print_json(record)
        return
    print_fields(
        record,
        [
            ("id", lambda row: row["id"]),
            ("name", lambda row: row["name"]),
            ("image", lambda row: row["image"]),
            ("serverless", lambda row: row.get("serverless")),
            ("public", lambda row: row.get("public")),
            ("disk", lambda row: f"{row['disk']} GB"),
            ("ports", lambda row: row.get("ports")),
            ("entrypoint", lambda row: row.get("entrypoint")),
            ("cmd", lambda row: row.get("cmd")),
            ("mounts", lambda row: row.get("mounts")),
            ("env", lambda row: sorted(row.get("env") or {})),
            ("registry", lambda row: row.get("registry")),
        ],
    )


@click.group()
def template():
    """Manage pod and serverless templates."""


@template.command(name="list")
@click.option(
    "--type",
    "source",
    type=click.Choice(["user", "official", "verified", "community", "all"]),
    default="user",
    show_default=True,
    help="List your templates or a public catalog.",
)
@click.option("--search", help="Match an id, name, or image (case-insensitive).")
@json_option
def template_list(source, search, as_json):
    """List your templates, or browse public templates with --type."""
    with api_errors():
        rows = []
        sources = (
            ["user", "official", "verified", "community"]
            if source == "all"
            else [source]
        )
        for selected in sources:
            if selected == "user":
                rows.extend(list_all("/v2/templates", "templates"))
            else:
                rows.extend(
                    list_all("/v2/catalog/templates", "templates", {"source": selected})
                )
    for row in rows:
        _validate_record(row, ("id",))
    rows = list({row["id"]: row for row in rows}.values())
    if search:
        term = search.casefold()
        rows = [
            row
            for row in rows
            if any(
                term in (row.get(key) or "").casefold()
                for key in ("id", "name", "image")
            )
        ]
    if as_json:
        print_json(rows)
        return
    print_table(
        rows,
        [
            ("ID", lambda row: row["id"]),
            ("NAME", lambda row: row.get("name")),
            ("IMAGE", lambda row: row.get("image")),
            ("SERVERLESS", lambda row: row.get("serverless")),
            ("PUBLIC", lambda row: row.get("public")),
        ],
        "no templates match",
    )


@template.command(name="get")
@click.argument("template_id", required=False, shell_complete=complete_template)
@json_option
def template_get(template_id, as_json):
    """Show a template by id, or pick one of your templates."""
    with api_errors():
        if template_id is None:
            template_id = pick("template", _choices(), "pass TEMPLATE_ID")
        record = run_rest_request("GET", f"/v2/templates/{_path_segment(template_id)}")
    _show(record, as_json)


def _options(function):
    options = [
        click.option("--name", help="Template name."),
        click.option("--image", help="Container image."),
        click.option(
            "--disk", type=click.IntRange(min=1), help="Container disk in GB."
        ),
        click.option(
            "--serverless/--pod", default=None, help="Template workload type."
        ),
        click.option(
            "--public/--private", default=None, help="Public catalog visibility."
        ),
        click.option(
            "--port",
            "ports",
            multiple=True,
            help="Exposed port, such as 8888/http. Repeatable.",
        ),
        click.option(
            "--env", multiple=True, help="Environment variable KEY=VALUE. Repeatable."
        ),
        click.option("--cmd", help="Container command, parsed as shell words."),
        click.option(
            "--entrypoint", help="Container entrypoint, parsed as shell words."
        ),
        click.option(
            "--registry",
            help="Registry credential id or name. An empty value clears it.",
        ),
        click.option(
            "--volume-size",
            type=click.IntRange(min=10),
            help="Persistent volume in GB (Pods only).",
        ),
        click.option(
            "--volume-path",
            help=f"Persistent volume mount path. Defaults to {DEFAULT_MOUNT_PATH} on create.",
        ),
    ]
    for option in reversed(options):
        function = option(function)
    return function


def _body(options, current=None, unset_env=()):
    body = container_fields(options, current, unset_env)
    for key in ("name", "serverless", "public"):
        if options[key] is not None:
            body[key] = options[key]
    for key in ("name", "image"):
        if key in body and not body[key].strip():
            raise click.UsageError(f"--{key} cannot be empty")
    size, path = options["volume_size"], options["volume_path"]
    if size is not None or path is not None:
        if body.get("serverless", (current or {}).get("serverless", False)):
            raise click.UsageError("persistent volumes apply to pod templates only")
        mount = ((current or {}).get("mounts") or {}).get("persistent") or {}
        size = size if size is not None else mount.get("size")
        if size is None:
            raise click.UsageError("pass --volume-size when adding a persistent volume")
        path = path if path is not None else mount.get("path", DEFAULT_MOUNT_PATH)
        if not path.startswith("/"):
            raise click.UsageError("--volume-path must be an absolute container path")
        body["mounts"] = {"persistent": {"size": size, "path": path}}
    return body


@template.command(name="create")
@_options
@json_option
def template_create(as_json, **options):
    """Create a template with --name and --image.

    Environment values are stored in the template. Use platform secret
    references for sensitive values.
    """
    if not options["name"] or not options["image"]:
        raise click.UsageError("pass --name and --image")
    with api_errors():
        body = _body(options)
        record = run_rest_request("POST", "/v2/templates", json=body)
    _show(record, as_json)


@template.command(name="update")
@click.argument("template_id", shell_complete=complete_template)
@_options
@click.option(
    "--unset-env", multiple=True, help="Remove an environment variable. Repeatable."
)
@click.option("--clear-ports", is_flag=True, help="Remove all exposed ports.")
@json_option
def template_update(template_id, unset_env, clear_ports, as_json, **options):
    """Update a template. Unspecified settings are retained.

    --env edits individual keys. --port replaces the exposed ports.
    """
    if clear_ports and options["ports"]:
        raise click.UsageError("use either --port or --clear-ports")
    with api_errors():
        current = None
        path = f"/v2/templates/{_path_segment(template_id)}"
        if (
            options["env"]
            or unset_env
            or options["volume_size"] is not None
            or options["volume_path"] is not None
        ):
            current = run_rest_request("GET", path)
            if not current:
                raise click.ClickException("template information is unavailable")
        body = _body(options, current, unset_env)
        if clear_ports:
            body["ports"] = []
        if not body:
            raise click.UsageError("pass at least one setting to update")
        record = run_rest_request("PATCH", path, json=body)
    _show(record, as_json)


@template.command(name="delete")
@click.argument("template_id", shell_complete=complete_template)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt.")
def template_delete(template_id, yes):
    """Delete a template."""
    confirm(f"delete template {template_id}?", yes)
    with api_errors():
        run_rest_request("DELETE", f"/v2/templates/{_path_segment(template_id)}")
    ui.success(f"deleted template [white]{escape(template_id)}[/white]")
