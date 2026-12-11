import json
from unittest.mock import call, patch

import aiohttp
import pytest
from botocore.exceptions import EndpointConnectionError
from click.shell_completion import ShellComplete
from click.testing import CliRunner

import runpod
import runpod.error
import runpod.global_volume_transfer as gvt
import runpod.network_volume_transfer as nvt
from runpod.rp_cli.main import cli
from runpod.user_agent import USER_AGENT

VOLUME = {
    "id": "vol1",
    "name": "models",
    "size": 100,
    "dataCenter": "EU-RO-1",
    "type": "STANDARD",
}
GLOBAL_VOLUME = {
    "id": "cmvfsn771000007jp15tn8esm",
    "name": "capy-test-global-renamed",
    "createdAt": "2026-09-24T00:00:00Z",
    "createdByUserId": "user_example",
}
DATACENTERS = [
    {"id": "EU-RO-1", "region": "EUROPE", "networkVolumeTypes": ["STANDARD"]},
    {"id": "EU-FR-1", "region": "EUROPE", "networkVolumeTypes": ["HIGH_PERFORMANCE"]},
    {
        "id": "EU-CZ-1",
        "region": "EUROPE",
        "networkVolumeTypes": ["STANDARD", "HIGH_PERFORMANCE"],
    },
    {"id": "EU-SE-1", "region": "EUROPE", "networkVolumeTypes": []},
    {"id": "US-TX-3", "region": "NORTH_AMERICA", "networkVolumeTypes": ["STANDARD"]},
]


def invoke(command, **kwargs):
    return CliRunner().invoke(cli, f"volume {command}", **kwargs)


@pytest.fixture
def rest():
    with patch("runpod.rp_cli.volume.run_rest_request", return_value=VOLUME) as mock:
        yield mock


@pytest.fixture
def listing():
    with patch(
        "runpod.rp_cli.volume.list_all",
        side_effect=lambda path, collection: (
            [GLOBAL_VOLUME] if collection == "globalVolumes" else [VOLUME]
        ),
    ) as mock:
        yield mock


@pytest.fixture
def datacenters():
    with patch(
        "runpod.rp_cli.compute.list_datacenters", return_value=DATACENTERS
    ) as mock:
        yield mock


@pytest.fixture(params=["network", "global"])
def resource(request, rest):
    kind = request.param
    record = GLOBAL_VOLUME if kind == "global" else VOLUME
    rest.return_value = record
    return kind, record, "--global" if kind == "global" else ""


def test_list_table_and_json(resource, listing):
    kind, record, flag = resource
    result = invoke(f"list {flag}")
    assert result.exit_code == 0, result.output
    assert record["id"] in result.output
    if kind == "global":
        assert "global" in result.output
        assert VOLUME["id"] not in result.output
        assert record["createdByUserId"] not in result.output
    else:
        for text in (
            "ID",
            "DATA CENTER",
            "TYPE",
            "TIER",
            "100 GB",
            "EU-RO-1",
            "standard",
            "network",
            "global",
            GLOBAL_VOLUME["id"],
        ):
            assert text in result.output
    result = invoke(f"list {flag} --json")
    expected = [{**GLOBAL_VOLUME, "kind": "global"}]
    if kind == "network":
        expected.insert(0, {**VOLUME, "kind": "network"})
    assert json.loads(result.output) == expected
    calls = [call("/v2/global-volumes", "globalVolumes")]
    if kind == "network":
        calls.insert(0, call("/v2/network-volumes", "networkVolumes"))
    assert listing.call_args_list == calls * 2


def test_list_empty(listing):
    listing.side_effect = None
    listing.return_value = []
    assert "no volumes" in invoke("list").output


def test_get_fields_and_json(resource, rest):
    kind, record, flag = resource
    result = invoke(f"get {record['id']} {flag}")
    assert result.exit_code == 0, result.output
    for value in record.values():
        assert str(value).lower() in result.output.lower()
    result = invoke(f"get {record['id']} {flag} --json")
    assert json.loads(result.output) == record
    rest.assert_called_with("GET", f"/v2/{kind}-volumes/{record['id']}")


def test_get_picker(rest, listing):
    with patch("runpod.rp_cli.volume.pick", return_value="vol1") as pick:
        result = invoke("get")
    assert result.exit_code == 0, result.output
    assert pick.call_args.args[1] == [
        ("vol1", "network  models  100 GB  EU-RO-1  standard"),
        (GLOBAL_VOLUME["id"], f"global  {GLOBAL_VOLUME['name']}"),
    ]
    rest.assert_called_once_with("GET", "/v2/network-volumes/vol1")


def test_missing_id_requires_terminal(rest, listing):
    result = invoke("get")
    assert result.exit_code == 2
    assert "pass VOLUME_ID" in result.output
    rest.assert_not_called()


@pytest.mark.parametrize(
    "command,exception",
    [
        ("get vol1", runpod.error.QueryError("not found", status_code=404)),
        ("get vol1", runpod.error.AuthenticationError("bad key")),
        (
            "delete vol1 --global --yes",
            runpod.error.QueryError("still mounted", status_code=409),
        ),
    ],
)
def test_api_errors_are_clean(rest, command, exception):
    rest.side_effect = exception
    result = invoke(command)
    assert result.exit_code == 1
    assert str(exception) in result.output


def test_create_exact_data_center(rest, datacenters):
    result = invoke(
        "create --name models --size 100 --data-center EU-RO-1 --tier standard"
    )
    assert result.exit_code == 0, result.output
    datacenters.assert_not_called()
    rest.assert_called_once_with(
        "POST",
        "/v2/network-volumes",
        json={
            "name": "models",
            "size": 100,
            "dataCenter": "EU-RO-1",
            "type": "STANDARD",
        },
    )
    assert "created network volume" in result.output


@pytest.mark.parametrize(
    "options,candidates",
    [
        ("--region eu --tier high_performance", ["EU-FR-1", "EU-CZ-1"]),
        ("--tier standard", ["EU-RO-1", "EU-CZ-1", "US-TX-3"]),
        ("--region eu --region na", ["EU-RO-1", "EU-FR-1", "EU-CZ-1", "US-TX-3"]),
    ],
)
def test_create_filters_picker_candidates(rest, datacenters, options, candidates):
    with patch("runpod.rp_cli.volume.pick", return_value=candidates[0]) as pick:
        result = invoke(f"create --name m --size 10 {options} --json")
    assert result.exit_code == 0, result.output
    assert [value for value, _ in pick.call_args.args[1]] == candidates
    assert rest.call_args.kwargs["json"]["dataCenter"] == candidates[0]
    assert json.loads(result.output) == VOLUME


def test_create_single_region_match_uses_default_tier(rest, datacenters):
    result = invoke("create --name m --size 10 --region na")
    assert result.exit_code == 0, result.output
    rest.assert_called_once_with(
        "POST",
        "/v2/network-volumes",
        json={
            "name": "m",
            "size": 10,
            "dataCenter": "US-TX-3",
        },
    )


@pytest.mark.parametrize(
    "options,code,message",
    [
        ("--region eu", 2, "EU-RO-1, EU-FR-1, EU-CZ-1"),
        ("--region na --tier high_performance", 1, "no data center"),
        ("--region mars", 1, "unknown region"),
        ("--region eu --data-center EU-RO-1", 2, "either --region or --data-center"),
        ("--size 5000", 2, "4096"),
    ],
)
def test_create_rejects_invalid_placement_and_size(
    rest, datacenters, options, code, message
):
    result = invoke(f"create --name m --size 10 {options}")
    assert result.exit_code == code
    assert message in result.output
    rest.assert_not_called()


def test_create_requires_network_size(rest):
    result = invoke("create --name m --data-center EU-RO-1")
    assert result.exit_code == 2
    assert "pass --size" in result.output
    rest.assert_not_called()


@pytest.mark.parametrize("kind", ["global", "GLOBAL"])
def test_create_global(rest, kind):
    rest.return_value = GLOBAL_VOLUME
    result = invoke(f"create --name shared --type {kind}")
    assert result.exit_code == 0, result.output
    rest.assert_called_once_with("POST", "/v2/global-volumes", json={"name": "shared"})


def test_create_explicit_network_type_and_tier(rest):
    result = invoke(
        "create --name data --type network --tier high_performance "
        "--size 100 --data-center EU-FR-1"
    )
    assert result.exit_code == 0, result.output
    rest.assert_called_once_with(
        "POST",
        "/v2/network-volumes",
        json={
            "name": "data",
            "size": 100,
            "dataCenter": "EU-FR-1",
            "type": "HIGH_PERFORMANCE",
        },
    )


@pytest.mark.parametrize(
    "options",
    ["--size 50", "--region eu", "--data-center EU-RO-1", "--tier standard"],
)
def test_global_creation_rejects_network_options(rest, options):
    result = invoke(f"create --name shared --type global {options}")
    assert result.exit_code == 2
    assert "do not apply to global volumes" in result.output
    rest.assert_not_called()


def test_create_help_distinguishes_storage_type_from_tier():
    result = invoke("create --help")
    assert result.exit_code == 0
    assert "--type [network|global]" in result.output
    assert "--tier [standard|high_performance]" in result.output
    assert "--global" not in result.output


@pytest.mark.parametrize(
    "command,message",
    [
        ("create --name s --type global --size 10 --region eu", "do not apply"),
        ("update vol1 --global --size 20", "global volumes have no size"),
        ("update vol1", "pass --name and/or --size"),
    ],
)
def test_invalid_updates_and_global_options(rest, command, message):
    result = invoke(command)
    assert result.exit_code == 2
    assert message in result.output
    rest.assert_not_called()


def test_rename_without_fetching(resource, rest):
    kind, record, flag = resource
    result = invoke(f"update {record['id']} {flag} --name renamed")
    assert result.exit_code == 0, result.output
    expected = [] if flag else [call("GET", f"/v2/network-volumes/{record['id']}")]
    expected.append(
        call("PATCH", f"/v2/{kind}-volumes/{record['id']}", json={"name": "renamed"})
    )
    assert rest.call_args_list == expected


@pytest.mark.parametrize(
    "command,target",
    [
        ("update vol1 --size 200 --name renamed", 200),
        ("update vol1 --size 100", 100),
        ("expand vol1 --size 250", 250),
        ("expand vol1 --size +50", 150),
    ],
)
def test_resize_requests(rest, command, target):
    updated = dict(VOLUME, size=target)
    rest.side_effect = [VOLUME, updated]
    result = invoke(f"{command} --json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == updated
    body = {"size": target}
    if "--name" in command:
        body["name"] = "renamed"
    assert rest.call_args_list == [
        call("GET", "/v2/network-volumes/vol1"),
        call("PATCH", "/v2/network-volumes/vol1", json=body),
    ]


def test_expand_human_output(rest):
    rest.side_effect = [VOLUME, dict(VOLUME, size=101)]
    result = invoke("expand vol1 --size +1")
    assert result.exit_code == 0, result.output
    assert "from 100 GB to 101 GB" in result.output


@pytest.mark.parametrize(
    "command,message",
    [
        ("update vol1 --size 50", "can only grow"),
        ("expand vol1 --size 50", "can only grow"),
        ("expand vol1 --size +0", "can only grow"),
        ("expand vol1 --size +4000", "at most 4096 GB"),
    ],
)
def test_resize_rejects_shrink_no_growth_and_overflow(rest, command, message):
    result = invoke(command)
    assert result.exit_code == 2
    assert message in result.output
    rest.assert_called_once_with("GET", "/v2/network-volumes/vol1")


@pytest.mark.parametrize("size", ["abc", "-5", "1.5"])
def test_expand_rejects_malformed_size_without_fetching(rest, size):
    result = invoke(f"expand vol1 --size {size}")
    assert result.exit_code == 2
    assert "is not a size" in result.output
    rest.assert_not_called()


def test_delete_yes(resource, rest):
    kind, record, flag = resource
    result = invoke(f"delete {record['id']} {flag} --yes")
    assert result.exit_code == 0, result.output
    expected = [] if flag else [call("GET", f"/v2/network-volumes/{record['id']}")]
    expected.append(call("DELETE", f"/v2/{kind}-volumes/{record['id']}"))
    assert rest.call_args_list == expected


@pytest.mark.parametrize("answer,code", [("y", 0), ("n", 1)])
def test_delete_confirmation(rest, answer, code):
    with patch("runpod.rp_cli.output.interactive", return_value=True):
        result = invoke("delete vol1", input=f"{answer}\n")
    assert result.exit_code == code
    assert "models  100 GB  EU-RO-1  standard" in result.output
    expected = [call("GET", "/v2/network-volumes/vol1")]
    if answer == "y":
        expected.append(call("DELETE", "/v2/network-volumes/vol1"))
    assert rest.call_args_list == expected


def test_delete_requires_yes_without_terminal(rest):
    result = invoke("delete vol1")
    assert result.exit_code == 2
    assert "pass --yes" in result.output
    rest.assert_called_once_with("GET", "/v2/network-volumes/vol1")


def test_completion_by_kind(resource, listing):
    kind, record, flag = resource
    args = ["volume", "get"] + ([flag] if flag else [])
    items = ShellComplete(cli, {}, "rp", "_RP_COMPLETE").get_completions(
        args, record["id"][:1]
    )
    assert [item.value for item in items] == [record["id"]]
    assert kind in items[0].help
    expected = [call("/v2/global-volumes", "globalVolumes")]
    if not flag:
        expected.insert(0, call("/v2/network-volumes", "networkVolumes"))
    assert listing.call_args_list == expected


def test_completion_suppresses_errors(listing):
    listing.side_effect = runpod.error.AuthenticationError("no key")
    items = ShellComplete(cli, {}, "rp", "_RP_COMPLETE").get_completions(
        ["volume", "expand"], ""
    )
    assert items == []


SUMMARY = {"files_transferred": 2, "files_skipped": 1, "bytes_transferred": 10}
FILES = [
    {"path": "data/sub/", "type": "directory", "size": None, "modifiedAt": None},
    {
        "path": "data/a.bin",
        "type": "file",
        "size": 5,
        "modifiedAt": "2026-12-01T00:00:00.000Z",
    },
]


@pytest.fixture
def global_volume(monkeypatch):
    """a logged-in user whose global volume "shared" resolves to its id."""
    monkeypatch.setattr(runpod, "api_key", "rpa_test")
    monkeypatch.setattr(
        gvt, "_resolve_volume", lambda reference, **kwargs: GLOBAL_VOLUME["id"]
    )


def test_global_upload_json(global_volume, tmp_path):
    calls = []

    def upload(volume, source, target, **kwargs):
        assert volume._user_agent == USER_AGENT
        calls.append((volume.reference, source, target, kwargs))
        return SUMMARY

    with patch.object(runpod.GlobalVolume, "upload", autospec=True, side_effect=upload):
        result = invoke(
            f"upload --global shared {tmp_path} data --json --concurrency 2"
        )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "volumeId": GLOBAL_VOLUME["id"],
        "source": str(tmp_path),
        "destination": "data",
        "filesTransferred": 2,
        "filesSkipped": 1,
        "bytesTransferred": 10,
    }
    ((reference, _, _, kwargs),) = calls
    assert reference == "shared"
    # no s3 keys or endpoint reach a global volume transfer
    assert sorted(kwargs) == ["concurrency", "force", "progress"]
    assert kwargs["concurrency"] == 2


def test_global_download_prints_summary(global_volume):
    with patch.object(
        runpod.GlobalVolume, "download", autospec=True, return_value=SUMMARY
    ) as download:
        result = invoke("download --global shared data/ out/")
    assert result.exit_code == 0, result.output
    assert "downloaded 2 file(s), 10 bytes; skipped 1 unchanged" in result.output
    assert download.call_args.args[1:] == ("data/", "out/")


def test_network_transfer_json_names_the_data_center(monkeypatch, tmp_path):
    monkeypatch.setattr(runpod, "api_key", "rpa_test")
    monkeypatch.setattr(
        nvt, "_resolve_volume", lambda reference, **kwargs: ("vol1", "EU-RO-1")
    )
    monkeypatch.setenv(nvt.ACCESS_KEY_ENV, "user_env")
    monkeypatch.setenv(nvt.SECRET_KEY_ENV, "rps_env")
    with patch.object(
        runpod.NetworkVolume, "upload", autospec=True, return_value=SUMMARY
    ):
        result = invoke(f"upload models {tmp_path} --json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "volumeId": "vol1",
        "dataCenterId": "EU-RO-1",
        "source": str(tmp_path),
        "destination": "(default)",
        "filesTransferred": 2,
        "filesSkipped": 1,
        "bytesTransferred": 10,
    }


def test_transfer_json_keeps_the_picker_and_prompts_off_stdout(monkeypatch, tmp_path):
    monkeypatch.setattr(runpod, "api_key", "rpa_test")
    monkeypatch.setattr("runpod.rp_cli.volume._interactive", lambda: True)
    monkeypatch.setattr(nvt, "_list_volumes", lambda: [VOLUME])
    monkeypatch.setattr(
        nvt, "_resolve_volume", lambda reference, **kwargs: ("vol1", "EU-RO-1")
    )
    monkeypatch.delenv(nvt.ACCESS_KEY_ENV, raising=False)
    monkeypatch.delenv(nvt.SECRET_KEY_ENV, raising=False)
    monkeypatch.setattr(nvt, "saved_s3_keys", lambda: (None, None))
    with patch.object(
        runpod.NetworkVolume, "upload", autospec=True, return_value=SUMMARY
    ):
        result = invoke(
            f"upload {tmp_path} --json", input="1\nuser_typed\nrps_typed\nn\n"
        )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["volumeId"] == "vol1"
    assert "1. models  vol1  100 GB  EU-RO-1" in result.stderr
    assert "s3 access key" in result.stderr


@pytest.mark.parametrize(
    "options,message",
    [
        (
            "shared {path} --s3-access-key a --endpoint-url https://x",
            "--s3-access-key, --endpoint-url do not apply to global volumes",
        ),
        ("{path}", "pass VOLUME first (a global volume id or name)"),
    ],
)
def test_global_transfer_usage_errors(global_volume, tmp_path, options, message):
    result = invoke(f"upload --global {options.format(path=tmp_path)}")
    assert result.exit_code == 2
    assert message in result.output


def test_unreachable_global_storage_says_rerun(global_volume, tmp_path):
    unreachable = EndpointConnectionError(endpoint_url="https://g1.storage.example")
    with patch.object(
        runpod.GlobalVolume, "upload", autospec=True, side_effect=unreachable
    ):
        result = invoke(f"upload --global shared {tmp_path}")
    assert result.exit_code == 1
    assert "re-run the same command to resume" in result.output
    # the s3 api hint is about network volume data centers
    assert nvt.S3_DOCS_URL not in result.output


def test_ls_table_and_json(global_volume):
    with patch.object(gvt, "list_files", return_value=FILES) as listing:
        table = invoke("ls --global shared data --recursive")
        as_json = invoke("ls --global shared data --json")
    assert table.exit_code == 0, table.output
    for text in ("PATH", "MODIFIED", "data/a.bin", "directory", "2026-12-01"):
        assert text in table.output
    assert json.loads(as_json.stdout) == FILES
    assert listing.call_args_list == [
        call(GLOBAL_VOLUME["id"], "data", True),
        call(GLOBAL_VOLUME["id"], "data", False),
    ]


@pytest.mark.parametrize(
    "command,message",
    [
        ("ls shared", "works on global volumes: pass --global"),
        ("rm shared a.bin", "works on global volumes: pass --global"),
        ("rm --global shared / --recursive --yes", "not the volume root"),
    ],
)
def test_file_command_usage_errors(global_volume, command, message):
    with patch.object(gvt, "delete_files") as delete:
        result = invoke(command)
    assert result.exit_code == 2
    assert message in result.output
    delete.assert_not_called()


def test_rm_json(global_volume):
    with patch.object(gvt, "delete_files", return_value=1) as delete:
        result = invoke("rm --global shared /data/a.bin --json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "volumeId": GLOBAL_VOLUME["id"],
        "path": "data/a.bin",
        "deletedCount": 1,
    }
    delete.assert_called_once_with(GLOBAL_VOLUME["id"], "data/a.bin", False)


def test_rm_recursive_needs_confirmation(global_volume):
    with patch.object(gvt, "delete_files", return_value=3) as delete:
        refused = invoke("rm --global shared data/ --recursive")
        confirmed = invoke("rm --global shared data/ --recursive --yes")
    assert refused.exit_code == 2
    assert "pass --yes" in refused.output
    assert confirmed.exit_code == 0, confirmed.output
    assert "deleted data/ (3 object(s))" in confirmed.output
    delete.assert_called_once_with(GLOBAL_VOLUME["id"], "data/", True)


def test_rm_stopped_partway_says_rerun(global_volume):
    stopped = gvt.GlobalVolumeTransferError("deleted 4 object(s)", resumable=True)
    with patch.object(gvt, "delete_files", side_effect=stopped):
        result = invoke("rm --global shared data/ --recursive --yes")
    assert result.exit_code == 1
    assert "deleted 4 object(s)\nre-run the same command to resume" in result.output


@pytest.mark.parametrize(
    "failing,command",
    [
        ("_resolve_volume", "rm --global shared a.bin"),
        ("list_files", "ls --global shared"),
    ],
)
def test_global_file_errors_are_clean(global_volume, failing, command):
    disabled = gvt.GlobalVolumeTransferError("not enabled for this account")
    with patch.object(gvt, failing, side_effect=disabled):
        result = invoke(command)
    assert result.exit_code == 1
    assert "Error: not enabled for this account" in result.output


@pytest.mark.parametrize(
    "failure,message",
    [
        (
            runpod.error.QueryError("Internal Server Error"),
            "Error: Internal Server Error",
        ),
        (aiohttp.ClientConnectionError("refused"), "could not reach the runpod api"),
    ],
)
def test_global_volume_lookup_failures_are_clean(monkeypatch, failure, message):
    monkeypatch.setattr(runpod, "api_key", "rpa_test")
    with patch.object(nvt, "_list_volumes", side_effect=failure):
        result = invoke("ls --global shared")
    assert result.exit_code == 1
    assert message in result.output


def test_ls_of_an_empty_folder_prints_its_name_as_text(global_volume):
    with patch.object(gvt, "list_files", return_value=[]):
        result = invoke("ls --global shared 'logs/[/old]/'")
    assert result.exit_code == 0, result.output
    assert "no files under logs/[/old]/" in result.output
