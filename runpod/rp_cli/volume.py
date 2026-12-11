import os
import re
import sys
from pathlib import Path

import click
from requests import RequestException

from runpod.api.ctl_commands import _path_segment
from runpod.api.rest import run_rest_request
from runpod.error import QueryError
from runpod.rp_cli import compute
from runpod.rp_cli import console as ui
from runpod.rp_cli.api import api_errors, list_all
from runpod.rp_cli.output import (
    completer,
    confirm,
    json_option,
    pick,
    print_fields,
    print_json,
    print_table,
)

NETWORK_FIELDS = [
    ("id", lambda row: row["id"]),
    ("name", lambda row: row["name"]),
    ("size", lambda row: f"{row['size']} GB"),
    ("data center", lambda row: row["dataCenter"]),
    ("type", lambda row: row["type"].lower()),
]
GLOBAL_FIELDS = [
    ("id", lambda row: row["id"]),
    ("name", lambda row: row["name"]),
    ("created", lambda row: row["createdAt"]),
    ("created by", lambda row: row["createdByUserId"]),
]
global_option = click.option(
    "--global",
    "kind",
    flag_value="global",
    default=None,
    help="Select global volumes only.",
)


def _label(record):
    if "size" not in record:
        return record["name"]
    return (
        f"{record['name']}  {record['size']} GB  "
        f"{record['dataCenter']}  {record['type'].lower()}"
    )


def _list_volumes(kind=None, failures=None):
    rows = []
    for volume_kind in ([kind] if kind else ["network", "global"]):
        try:
            records = list_all(f"/v2/{volume_kind}-volumes", f"{volume_kind}Volumes")
        except (QueryError, RequestException) as exc:
            if failures is None:
                raise
            failures.append(f"could not list {volume_kind} volumes: {exc}")
            continue
        rows.extend({**row, "kind": volume_kind} for row in records)
    return rows


def _choices(kind=None):
    failures = []
    rows = _list_volumes(kind, failures)
    for failure in failures:
        click.echo(f"Warning: {failure}", err=True)
    return [(row["id"], f"{row['kind']}  {_label(row)}") for row in rows]


def _complete_ids(ctx, param, incomplete):
    kind = "network" if ctx.command.name == "expand" else ctx.params.get("kind")
    return completer(lambda: _choices(kind))(ctx, param, incomplete)


def _get_volume(volume_id, kind=None):
    path_id = _path_segment(volume_id)
    if kind:
        return kind, run_rest_request("GET", f"/v2/{kind}-volumes/{path_id}")
    try:
        return "network", run_rest_request("GET", f"/v2/network-volumes/{path_id}")
    except QueryError as exc:
        if exc.status_code != 404:
            raise
    return "global", run_rest_request("GET", f"/v2/global-volumes/{path_id}")


def _show(record, kind, as_json, action=None):
    if as_json:
        print_json(record)
        return
    if action:
        ui.success(f"{action} {kind} volume [white]{record['id']}[/white]")
    print_fields(record, GLOBAL_FIELDS if kind == "global" else NETWORK_FIELDS)


def _data_center(regions, volume_type):
    datacenters = compute.list_datacenters()
    if regions:
        allowed = compute.resolve_regions(regions, datacenters)
        datacenters = [dc for dc in datacenters if dc["id"] in allowed]
    candidates = [
        dc
        for dc in datacenters
        if dc["networkVolumeTypes"]
        and (not volume_type or volume_type in dc["networkVolumeTypes"])
    ]
    scope = f"region {', '.join(regions)}" if regions else "the catalog"
    offered = (
        f"{volume_type.lower()} network volumes" if volume_type else "network volumes"
    )
    if not candidates:
        raise compute.ResolutionError(f"no data center in {scope} offers {offered}")
    if len(candidates) == 1:
        return candidates[0]["id"]
    return pick(
        "data center",
        [
            (
                dc["id"],
                f"{dc['id']}  {dc['region'].lower().replace('_', ' ')}  "
                + ", ".join(t.lower() for t in dc["networkVolumeTypes"]),
            )
            for dc in candidates
        ],
        f"several data centers in {scope} offer {offered} "
        f"({', '.join(dc['id'] for dc in candidates)}). pass one with --data-center",
    )


def _growth(volume_id, size, expand=False):
    text = str(size).strip()
    if not re.fullmatch(r"\+?\d+", text):
        raise click.BadParameter(
            f"'{size}' is not a size. use N for a total or +N to add N GB",
            param_hint="--size",
        )
    kind, record = _get_volume(volume_id)
    if kind == "global":
        raise click.UsageError("global volumes have no size to change")
    current = record["size"]
    target = current + int(text) if text.startswith("+") else int(text)
    if target < current or (expand and target == current):
        raise click.UsageError(
            f"network volumes can only grow: {volume_id} is {current} GB, "
            f"requested {target} GB"
        )
    if target > 4096:
        raise click.UsageError(
            f"network volumes hold at most 4096 GB, requested {target} GB"
        )
    return current, target


@click.group()
def volume():
    """Create, list, resize, and delete volumes, and manage files on them.

    upload and download use the S3-compatible API. On a network volume it
    needs S3 API keys (separate from your API key): set
    RUNPOD_S3_ACCESS_KEY and RUNPOD_S3_SECRET_KEY, pass the --s3-* flags,
    use saved config, or enter them when asked. With --global, transfers
    need only your API key, and ls and rm list and delete files. Re-run an
    interrupted transfer to resume it. Parts of a network volume upload
    that is never re-run stay in the volume's hidden .s3compat_uploads
    folder and count toward its size.
    """


@volume.command(name="list")
@global_option
@json_option
def volume_list(kind, as_json):
    """List network and global volumes together with their type."""
    failures = []
    with api_errors():
        rows = _list_volumes(kind, None if as_json else failures)
    if as_json:
        print_json(rows)
        return
    fields = [
        ("id", lambda row: row["id"]),
        ("name", lambda row: row["name"]),
        ("type", lambda row: row["kind"]),
        ("size", lambda row: f"{row['size']} GB" if "size" in row else None),
        ("data center", lambda row: row.get("dataCenter")),
        ("tier", lambda row: (row.get("type") or "").lower()),
    ]
    print_table(
        rows,
        [(label.upper(), value) for label, value in fields],
        (
            "volume inventory unavailable"
            if failures
            else "no volumes. create one with rp volume create"
        ),
    )
    if failures:
        raise click.ClickException(
            "incomplete volume inventory. " + ". ".join(failures)
        )


@volume.command(name="get")
@click.argument("volume_id", required=False, shell_complete=_complete_ids)
@global_option
@json_option
def volume_get(volume_id, kind, as_json):
    """Show one volume (pick one when VOLUME_ID is omitted)."""
    with api_errors():
        if volume_id is None:
            volume_id = pick("volume", _choices(kind), "pass VOLUME_ID")
        kind, record = _get_volume(volume_id, kind)
    _show(record, kind, as_json)


@volume.command(name="create")
@click.option("--name", required=True, help="Human-readable name.")
@click.option(
    "--size",
    type=click.IntRange(10, 4096),
    help="Storage in GB (10-4096). Required for network volumes.",
)
@click.option(
    "--region",
    "regions",
    multiple=True,
    help="Region (eu, na), id prefix (us, eu-ro), or data center id. Repeatable.",
)
@click.option("--data-center", help="Exact data center id, like EU-RO-1.")
@click.option(
    "--type",
    "kind",
    type=click.Choice(["network", "global"], case_sensitive=False),
    default="network",
    show_default=True,
    help="Storage type. Global volumes mount in any data center.",
)
@click.option(
    "--tier",
    "volume_type",
    type=click.Choice(["standard", "high_performance"], case_sensitive=False),
    help="Storage tier, immutable after creation. Defaults to the data center's "
    "primary tier.",
)
@json_option
def volume_create(name, size, regions, data_center, volume_type, kind, as_json):
    """Create a network volume in one data center, or a global volume.

    A region matching several data centers narrows to those offering
    the requested --tier, then prompts for one.

    \b
      rp volume create --name models --size 100 --region eu
      rp volume create --name scratch --size 50 --data-center EU-RO-1
      rp volume create --name shared --type global
    """
    kind = kind.lower()
    body = {"name": name}
    with api_errors():
        if kind == "global":
            given = [
                flag
                for flag, value in (
                    ("--size", size),
                    ("--region", regions),
                    ("--data-center", data_center),
                    ("--tier", volume_type),
                )
                if value
            ]
            if given:
                raise click.UsageError(
                    f"{', '.join(given)} do not apply to global volumes"
                )
        else:
            if size is None:
                raise click.UsageError("pass --size in GB for a network volume")
            if regions and data_center:
                raise click.UsageError("use either --region or --data-center")
            volume_type = volume_type.upper() if volume_type else None
            body.update(
                size=size,
                dataCenter=data_center or _data_center(regions, volume_type),
            )
            if volume_type:
                body["type"] = volume_type
        record = run_rest_request("POST", f"/v2/{kind}-volumes", json=body)
    _show(record, kind, as_json, "created")


@volume.command(name="update")
@click.argument("volume_id", shell_complete=_complete_ids)
@click.option("--name", help="New name.")
@click.option(
    "--size",
    type=click.IntRange(10, 4096),
    help="New size in GB; network volumes can only grow.",
)
@global_option
@json_option
def volume_update(volume_id, name, size, kind, as_json):
    """Rename and/or resize a volume."""
    if kind == "global" and size is not None:
        raise click.UsageError("global volumes have no size to change")
    body = {
        key: value
        for key, value in (("name", name), ("size", size))
        if value is not None
    }
    if not body:
        raise click.UsageError("pass --name and/or --size")
    with api_errors():
        if size is not None:
            _growth(volume_id, size)
            kind = "network"
        elif kind is None:
            kind, _ = _get_volume(volume_id)
        record = run_rest_request(
            "PATCH", f"/v2/{kind}-volumes/{_path_segment(volume_id)}", json=body
        )
    _show(record, kind, as_json, "updated")


@volume.command(name="expand")
@click.argument("volume_id", shell_complete=_complete_ids)
@click.option(
    "--size",
    required=True,
    metavar="N|+N",
    help="New total size in GB, or +N to add N GB.",
)
@json_option
def volume_expand(volume_id, size, as_json):
    """Grow a network volume; storage can never shrink."""
    with api_errors():
        current, target = _growth(volume_id, size, expand=True)
        record = run_rest_request(
            "PATCH",
            f"/v2/network-volumes/{_path_segment(volume_id)}",
            json={"size": target},
        )
    if as_json:
        print_json(record)
    else:
        ui.success(
            f"expanded [white]{volume_id}[/white] from {current} GB to {record['size']} GB"
        )


@volume.command(name="delete")
@click.argument("volume_id", shell_complete=_complete_ids)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt.")
@global_option
def volume_delete(volume_id, yes, kind):
    """Delete a volume and everything stored on it."""
    with api_errors():
        if kind is None or not yes:
            kind, record = _get_volume(volume_id, kind)
        path = f"/v2/{kind}-volumes/{_path_segment(volume_id)}"
        if not yes:
            confirm(
                f"delete {kind} volume {volume_id} ({_label(record)}) and all its data?",
                yes,
            )
        run_rest_request("DELETE", path)
    ui.success(f"deleted {kind} volume [white]{volume_id}[/white]")


def _transfer_options(func):
    options = [
        click.option("--s3-access-key", default=None, help="S3 API access key."),
        click.option("--s3-secret-key", default=None, help="S3 API secret key."),
        click.option("--endpoint-url", default=None, hidden=True),
        click.option(
            "--concurrency",
            default=4,
            show_default=True,
            type=click.IntRange(1, 64),
            help="Parallel requests.",
        ),
        click.option(
            "--force",
            is_flag=True,
            help="Transfer every file, even ones the size and time check calls unchanged.",
        ),
    ]
    for option in reversed(options):
        func = option(func)
    return func


class _ProgressRenderer:
    """draws one bar per file in flight and prints each finished file."""

    def __init__(self, bar, action_label):
        self._bar = bar
        self._action_label = action_label
        self._tasks = {}

    def __call__(self, event, path, nbytes):
        if event == "start":
            self._tasks[path] = self._bar.add_task(Path(path).name, total=nbytes)
            return
        task = self._tasks.get(path)
        if task is None:
            return
        if event in ("advance", "reuse"):
            self._bar.advance(task, nbytes)
        elif event == "done":
            self._bar.remove_task(self._tasks.pop(path))
            self._bar.console.print(f"  {self._action_label} {path}")


def _progress_bar():
    from rich.console import Console
    from rich.progress import (
        BarColumn,
        DownloadColumn,
        Progress,
        TextColumn,
        TransferSpeedColumn,
    )

    return Progress(
        TextColumn("{task.description}"),
        BarColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        console=Console(stderr=True),
        transient=True,
    )


def _cli_error(exc: Exception, kind=None) -> click.ClickException:
    """a transfer failure as a cli error, with a resume hint when re-running
    would resume."""
    from botocore.exceptions import EndpointConnectionError

    import runpod.network_volume_transfer as nvt

    hint = "\nre-run the same command to resume" if nvt.is_resumable(exc) else ""
    if isinstance(exc, EndpointConnectionError) and kind != "global":
        hint = (
            "\nif the volume's datacenter does not support the s3 api yet, "
            f"see {nvt.S3_DOCS_URL}; otherwise re-run the same command to resume"
        )
    return click.ClickException(f"{exc}{hint}")


def _invoke_transfer(transfer_method, source, target, opts, progress, retry_keys):
    """run the transfer, turning failures into cli errors. a rejection of
    saved keys propagates when `retry_keys`, so the caller can prompt."""
    import runpod.network_volume_transfer as nvt

    s3 = {}
    if opts["kind"] != "global":
        s3 = {
            "access_key": opts["s3_access_key"],
            "secret_key": opts["s3_secret_key"],
            "endpoint_url": opts["endpoint_url"],
        }
    try:
        return transfer_method(
            source,
            target,
            concurrency=opts["concurrency"],
            progress=progress,
            force=opts["force"],
            **s3,
        )
    except KeyboardInterrupt:
        click.echo("interrupted; re-run the same command to resume", err=True)
        raise SystemExit(130) from None
    except Exception as exc:  # noqa: BLE001 - surface transfer errors cleanly
        if retry_keys and isinstance(exc, nvt.RejectedS3Keys):
            raise
        raise _cli_error(exc, opts["kind"]) from exc


def _run_transfer(action_label, transfer_method, source, target, opts) -> dict:
    import runpod.network_volume_transfer as nvt

    retry_keys = bool(opts.get("_saved_keys")) and _interactive()
    while True:
        try:
            with _progress_bar() as bar:
                return _invoke_transfer(
                    transfer_method,
                    source,
                    target,
                    opts,
                    _ProgressRenderer(bar, action_label),
                    retry_keys,
                )
        except nvt.RejectedS3Keys as exc:
            # the bar is closed here, so the prompts draw cleanly
            retry_keys = False
            if not click.confirm(
                "saved s3 keys were rejected. enter a new pair?", default=True, err=True
            ):
                raise _cli_error(exc) from exc
            try:
                opts["s3_access_key"], opts["s3_secret_key"] = _prompt_s3_keys()
            except (click.ClickException, click.Abort):
                raise
            except Exception as save_exc:  # noqa: BLE001 - saving can fail
                raise _cli_error(save_exc) from save_exc


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _ensure_logged_in(ctx) -> None:
    """offer the browser login when no api key is set; the volume lookup
    needs one."""
    import runpod
    import runpod.network_volume_transfer as nvt
    from runpod.cli.groups.config.functions import get_credentials
    from runpod.rp_cli.main import login

    if runpod.api_key:
        return
    if not _interactive() or not click.confirm(
        "you are not logged in to runpod. log in now?", default=True
    ):
        raise click.ClickException(nvt.NOT_LOGGED_IN)
    ctx.invoke(login, no_open=False, api_key_opt=None, profile=runpod.profile)
    runpod.api_key = (get_credentials(runpod.profile) or {}).get("api_key")
    if not runpod.api_key:
        raise click.ClickException(nvt.NOT_LOGGED_IN)


def _pick_volume() -> str:
    """let the user choose one of their network volumes by number. the list
    and prompt go to stderr, like the progress bar, so stdout holds only the
    --json summary."""
    import runpod.network_volume_transfer as nvt

    if not _interactive():
        raise click.UsageError("pass VOLUME first (a network volume id or name)")
    try:
        volumes = nvt._list_volumes()
    except nvt.NetworkVolumeTransferError as exc:
        raise click.ClickException(str(exc)) from exc
    if not volumes:
        raise click.ClickException(
            "no network volumes yet: create one at https://console.runpod.io/user/storage"
        )
    for number, vol in enumerate(volumes, 1):
        datacenter = vol.get("dataCenterId") or vol.get("dataCenter")
        click.echo(
            f"  {number}. {vol['name']}  {vol['id']}  {vol.get('size')} GB  {datacenter}",
            err=True,
        )
    choice = click.prompt("volume", type=click.IntRange(1, len(volumes)), err=True)
    return volumes[choice - 1]["id"]


def _missing_keys_message() -> str:
    import runpod.network_volume_transfer as nvt

    return (
        "s3 api keys required (separate from your api key): set "
        f"{nvt.ACCESS_KEY_ENV} and {nvt.SECRET_KEY_ENV} or pass --s3-access-key "
        f"and --s3-secret-key (create keys at {nvt.S3_KEYS_URL})"
    )


def _prompt_s3_keys():
    """ask for the s3 keys on stderr, offering to save them for next time."""
    import runpod
    import runpod.network_volume_transfer as nvt
    from runpod.cli.groups.config.functions import set_s3_keys

    if not _interactive():
        raise click.ClickException(_missing_keys_message())
    click.echo(
        "network volume transfers use s3 api keys, separate from your api key.\n"
        f"create a pair at {nvt.S3_KEYS_URL} (s3 api keys).",
        err=True,
    )
    access = click.prompt("s3 access key", err=True)
    secret = click.prompt("s3 secret key", hide_input=True, err=True)
    if click.confirm("save them to ~/.runpod/config.toml?", default=True, err=True):
        set_s3_keys(access, secret, profile=runpod.profile)
    return access, secret


def _ensure_s3_keys(opts) -> None:
    """fill in the s3 keys from the flags, the environment, or the saved
    config, prompting for them when none are set."""
    import runpod.network_volume_transfer as nvt

    explicit = bool(opts["s3_access_key"] and opts["s3_secret_key"])
    env = bool(
        os.environ.get(nvt.ACCESS_KEY_ENV) and os.environ.get(nvt.SECRET_KEY_ENV)
    )
    keys = nvt.find_s3_keys(opts["s3_access_key"], opts["s3_secret_key"])
    opts["_saved_keys"] = bool(keys and not explicit and not env)
    opts["s3_access_key"], opts["s3_secret_key"] = keys or _prompt_s3_keys()


def _split_args(args, second: str, third: str):
    """[VOLUME] SECOND [THIRD]: a lone argument is SECOND, and the volume is
    picked interactively."""
    if not 1 <= len(args) <= 3:
        raise click.UsageError(f"expected [VOLUME] {second} [{third}]")
    if len(args) == 1:
        return None, args[0], None
    return args[0], args[1], args[2] if len(args) == 3 else None


def _transfer(ctx, action_label, method_name, reference, source, target, opts) -> None:
    """the checks every transfer needs, in order: login, volume, and the s3
    keys of a network volume. a global volume transfer mints a session token
    with the api key instead."""
    import runpod.network_volume_transfer as nvt
    from runpod.apps import GlobalVolume, NetworkVolume
    from runpod.apps.volume import VolumeError
    from runpod.user_agent import USER_AGENT

    kind = opts["kind"]
    s3_options = ("s3_access_key", "s3_secret_key", "endpoint_url")
    given = [f"--{key.replace('_', '-')}" for key in s3_options if opts[key]]
    if kind == "global" and given:
        raise click.UsageError(f"{', '.join(given)} do not apply to global volumes")
    if kind == "global" and not reference:
        raise click.UsageError("pass VOLUME first (a global volume id or name)")
    _ensure_logged_in(ctx)
    target_volume: GlobalVolume | NetworkVolume
    try:
        if kind == "global":
            target_volume = GlobalVolume(reference, create=False)
            target_volume._user_agent = USER_AGENT
            result = {"volumeId": target_volume._volume_id()}
        else:
            target_volume = NetworkVolume(reference or _pick_volume(), create=False)
            target_volume._user_agent = USER_AGENT
            # the volume caches this lookup, so the transfer does not repeat it
            volume_id, datacenter, _ = target_volume._s3_location(opts["endpoint_url"])
            result = {"volumeId": volume_id, "dataCenterId": datacenter}
    except (nvt.NetworkVolumeTransferError, VolumeError) as exc:
        raise click.ClickException(str(exc)) from exc
    if kind != "global":
        _ensure_s3_keys(opts)
    method = getattr(target_volume, method_name)
    summary = _run_transfer(action_label, method, source, target, opts)
    if opts["as_json"]:
        print_json(
            {
                **result,
                "source": source,
                "destination": target or "(default)",
                "filesTransferred": summary["files_transferred"],
                "filesSkipped": summary["files_skipped"],
                "bytesTransferred": summary["bytes_transferred"],
            }
        )
        return
    click.echo(
        f"{action_label} {summary['files_transferred']} file(s), "
        f"{summary['bytes_transferred']} bytes; "
        f"skipped {summary['files_skipped']} unchanged"
    )


@volume.command(name="upload")
@click.argument(
    "args", nargs=-1, required=True, metavar="[VOLUME] LOCAL_PATH [REMOTE_PATH]"
)
@_transfer_options
@global_option
@json_option
@click.pass_context
def volume_upload(ctx, args, **opts):
    """Upload a file or folder to a volume.

    VOLUME is the volume's id or name. Give only LOCAL_PATH to pick the
    volume from a list. REMOTE_PATH defaults to the local name. A folder's
    contents go under REMOTE_PATH/.
    Files whose remote copy has the same size and is not older are skipped;
    --force sends them anyway. With --global, name the volume; no S3 keys
    are needed.
    """
    reference, local_path, remote_path = _split_args(args, "LOCAL_PATH", "REMOTE_PATH")
    if not Path(local_path).exists():
        raise click.UsageError(f"local path {local_path} does not exist")
    _transfer(ctx, "uploaded", "upload", reference, local_path, remote_path, opts)


@volume.command(name="download")
@click.argument(
    "args", nargs=-1, required=True, metavar="[VOLUME] REMOTE_PATH [LOCAL_PATH]"
)
@_transfer_options
@global_option
@json_option
@click.pass_context
def volume_download(ctx, args, **opts):
    """Download a file or folder from a volume.

    VOLUME is the volume's id or name. Give only REMOTE_PATH to pick the
    volume from a list. A REMOTE_PATH ending in / is a folder. LOCAL_PATH defaults to the remote
    name. Local files of the same size and not older than the remote copy
    are skipped; --force fetches them anyway. With --global, name the
    volume; no S3 keys are needed.
    """
    reference, remote_path, local_path = _split_args(args, "REMOTE_PATH", "LOCAL_PATH")
    _transfer(ctx, "downloaded", "download", reference, remote_path, local_path, opts)


def _global_volume_id(ctx, kind, command, reference) -> str:
    """the id of the global volume `reference`; ls and rm work on global
    volumes only."""
    import runpod.global_volume_transfer as gvt
    import runpod.network_volume_transfer as nvt

    if kind != "global":
        raise click.UsageError(f"{command} works on global volumes: pass --global")
    _ensure_logged_in(ctx)
    try:
        return gvt._resolve_volume(reference)
    except nvt.NetworkVolumeTransferError as exc:
        raise click.ClickException(str(exc)) from exc


@volume.command(name="ls")
@click.argument("reference", metavar="VOLUME")
@click.argument("path", default="")
@click.option("--recursive", is_flag=True, help="List every file under PATH.")
@global_option
@json_option
@click.pass_context
def volume_ls(ctx, reference, path, recursive, kind, as_json):
    """List the files and folders under PATH on a global volume.

    VOLUME is the volume's id or name. PATH defaults to the volume root.
    """
    from rich.markup import escape

    import runpod.global_volume_transfer as gvt

    volume_id = _global_volume_id(ctx, kind, "ls", reference)
    try:
        files = gvt.list_files(volume_id, path, recursive)
    except gvt.GlobalVolumeTransferError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        print_json(files)
        return
    print_table(
        files,
        [
            ("PATH", lambda row: row["path"]),
            ("TYPE", lambda row: row["type"]),
            ("SIZE", lambda row: row["size"]),
            ("MODIFIED", lambda row: row["modifiedAt"]),
        ],
        f"no files under {escape(path) if path else 'the volume root'}",
    )


@volume.command(name="rm")
@click.argument("reference", metavar="VOLUME")
@click.argument("path")
@click.option(
    "--recursive", is_flag=True, help="Delete a folder and everything under it."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt.")
@global_option
@json_option
@click.pass_context
def volume_rm(ctx, reference, path, recursive, yes, kind, as_json):
    """Delete a file, or with --recursive a folder, on a global volume.

    VOLUME is the volume's id or name. --recursive asks for confirmation
    unless --yes is given.
    """
    from rich.markup import escape

    import runpod.global_volume_transfer as gvt

    path = path.lstrip("/")
    if not path:
        raise click.UsageError("PATH must name a file or folder, not the volume root")
    volume_id = _global_volume_id(ctx, kind, "rm", reference)
    if recursive:
        confirm(
            f"delete {path} and everything under it from global volume {volume_id}?",
            yes,
        )
    try:
        deleted = gvt.delete_files(volume_id, path, recursive)
    except gvt.GlobalVolumeTransferError as exc:
        raise _cli_error(exc) from exc
    if as_json:
        print_json({"volumeId": volume_id, "path": path, "deletedCount": deleted})
        return
    ui.success(f"deleted [white]{escape(path)}[/white] ({deleted} object(s))")
