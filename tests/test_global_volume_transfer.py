"""tests for global volume files: api calls, session tokens, and transfers."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests
from botocore.exceptions import ClientError

import runpod
import runpod.error
import runpod.global_volume_transfer as gvt
import runpod.network_volume_transfer as nvt
from runpod.api._session import shared_requests_session
from runpod.user_agent import APPS_USER_AGENT
from tests.test_network_volume_transfer import FakeS3, _client_error

LIST = "globalStoreBucketGetFiles"
DELETE = "globalStoreBucketDeleteFiles"
MINT = "globalStoreBucketCreateSessionToken"
TOKEN = {
    "accessKeyId": "tid_key",
    "secretAccessKey": "tsec_secret",
    "sessionToken": "session-token",
    "endpointUrl": "https://g1.storage.example",
    "bucketName": "bucket-1",
    "region": "auto",
    "expiresAt": "2099-01-01T00:00:00.000Z",
}


def _answer(field, value):
    return {"data": {field: value}}


def _page(edges, cursor=None):
    return _answer(
        LIST,
        {
            "edges": edges,
            "pagination": {"hasNextPage": bool(cursor), "nextCursor": cursor},
        },
    )


def _deleted(count, more):
    return _answer(DELETE, {"deletedCount": count, "hasMore": more})


def _token(minutes, **changes):
    expires = datetime.now(UTC) + timedelta(minutes=minutes)
    return _answer(
        MINT,
        {**TOKEN, "expiresAt": expires.strftime("%Y-%m-%dT%H:%M:%S.000Z"), **changes},
    )


@pytest.fixture(autouse=True)
def logged_in(monkeypatch):
    monkeypatch.setattr(runpod, "api_key", "rpa_test")


@pytest.fixture
def graphql():
    with patch.object(gvt, "run_graphql_query") as mock:
        yield mock


def _variables(graphql):
    return [c.kwargs["variables"] for c in graphql.call_args_list]


# ------------------------------------------------------------ ls and rm


def test_list_files_pages_and_maps_entries(graphql):
    graphql.side_effect = [
        _page(
            [
                {
                    "path": "models/a/",
                    "type": "DIRECTORY",
                    "size": None,
                    "modifiedAt": None,
                }
            ],
            cursor="c1",
        ),
        _page(
            [
                {
                    "path": "models/b.bin",
                    "type": "FILE",
                    "size": 5.0,
                    "modifiedAt": "2026-12-01T00:00:00.000Z",
                }
            ]
        ),
    ]
    assert gvt.list_files("gv1", "/models") == [
        {"path": "models/a/", "type": "directory", "size": None, "modifiedAt": None},
        {
            "path": "models/b.bin",
            "type": "file",
            "size": 5,
            "modifiedAt": "2026-12-01T00:00:00.000Z",
        },
    ]
    query = {"bucketId": "gv1", "path": "models/", "recursive": False}
    assert _variables(graphql) == [
        {"input": query, "pagination": {"cursor": None}},
        {"input": query, "pagination": {"cursor": "c1"}},
    ]


@pytest.mark.parametrize(
    "path, listed", [("", ""), ("/", ""), ("models/", "models/"), ("a/b", "a/b/")]
)
def test_list_files_asks_for_a_directory_path(graphql, path, listed):
    graphql.return_value = _page([])
    assert gvt.list_files("gv1", path, recursive=True) == []
    assert _variables(graphql)[0]["input"] == {
        "bucketId": "gv1",
        "path": listed,
        "recursive": True,
    }


@pytest.mark.parametrize("cursor", [None, "c1"])
def test_list_files_stops_on_a_cursor_that_does_not_advance(graphql, cursor):
    stuck = {"edges": [], "pagination": {"hasNextPage": True, "nextCursor": cursor}}
    graphql.side_effect = [_page([], cursor="c1"), _answer(LIST, stuck)]
    with pytest.raises(gvt.GlobalVolumeTransferError, match="missing or repeated"):
        gvt.list_files("gv1")
    assert graphql.call_count == 2


def test_delete_repeats_until_nothing_is_left(graphql):
    graphql.side_effect = [_deleted(5, True), _deleted(0, True), _deleted(3, False)]
    assert gvt.delete_files("gv1", "/models/", recursive=True) == 8
    assert (
        _variables(graphql)
        == [{"input": {"bucketId": "gv1", "path": "models/", "recursive": True}}] * 3
    )


def test_delete_stops_after_two_calls_that_remove_nothing(graphql):
    graphql.side_effect = [_deleted(4, True), _deleted(0, True), _deleted(0, True)]
    with pytest.raises(
        gvt.GlobalVolumeTransferError, match=r"objects left \(4 deleted\)"
    ) as raised:
        gvt.delete_files("gv1", "models/", recursive=True)
    assert raised.value.resumable
    assert graphql.call_count == 3


def test_delete_failure_after_a_batch_counts_what_was_deleted(graphql):
    graphql.side_effect = [_deleted(4, True), requests.ConnectionError("reset")]
    with pytest.raises(
        gvt.GlobalVolumeTransferError,
        match=r"deleted 4 object\(s\) under models/, then: could not reach",
    ) as raised:
        gvt.delete_files("gv1", "models/", recursive=True)
    assert raised.value.resumable


# ---------------------------------------------------------------- errors


@pytest.mark.parametrize(
    "code, expected",
    [
        (
            "UNAUTHORIZED",
            "the api key is not allowed to do this: listing and downloads need "
            "read access to the volume, uploads and deletes need write access: "
            "denied",
        ),
        # the api's own message already names the cause
        ("GLOBAL_VOLUME_FILES_NOT_ENABLED", "denied"),
        ("INVALID_INPUT", "denied"),
    ],
)
def test_api_errors_name_the_cause(graphql, code, expected):
    graphql.side_effect = runpod.error.QueryError(
        "denied", errors=[{"message": "denied", "extensions": {"code": code}}]
    )
    with pytest.raises(gvt.GlobalVolumeTransferError) as raised:
        gvt.list_files("gv1")
    assert str(raised.value) == expected
    assert not raised.value.resumable


def test_error_code_comes_through_the_graphql_client():
    response = Mock(status_code=200)
    response.json.return_value = {
        "errors": [{"message": "Unauthorized", "extensions": {"code": "UNAUTHORIZED"}}]
    }
    with patch.object(shared_requests_session(), "post", return_value=response):
        with pytest.raises(
            gvt.GlobalVolumeTransferError, match="need write access: Unauthorized$"
        ):
            gvt.delete_files("gv1", "a.bin")


@pytest.mark.parametrize(
    "key, expected", [(None, nvt.NOT_LOGGED_IN), ("rpa_test", nvt.API_KEY_REJECTED)]
)
def test_authentication_errors_say_how_to_log_in(graphql, monkeypatch, key, expected):
    monkeypatch.setattr(runpod, "api_key", key)
    graphql.side_effect = runpod.error.AuthenticationError("Unauthorized")
    with pytest.raises(gvt.GlobalVolumeTransferError) as raised:
        gvt.list_files("gv1")
    assert str(raised.value) == expected


def test_unreachable_api_is_resumable(graphql):
    graphql.side_effect = requests.ConnectionError("connection refused")
    with pytest.raises(gvt.GlobalVolumeTransferError) as raised:
        gvt.delete_files("gv1", "a.bin")
    assert nvt.is_resumable(raised.value)


def test_refused_token_is_not_reported_as_s3_keys(tmp_path):
    fake = FakeS3()
    fake.fail = lambda op, kw: _client_error("AccessDenied", 403)
    transfer = nvt._Transfer(
        fake,
        "bucket-1",
        "https://g1",
        1,
        None,
        state_dir=tmp_path / "state",
        explain=gvt._explained,
    )
    src = tmp_path / "a.txt"
    src.write_text("a")
    with pytest.raises(
        gvt.GlobalVolumeTransferError, match="refused the session token"
    ) as raised:
        transfer.upload(src, "a.txt")
    assert not isinstance(raised.value, nvt.RejectedS3Keys)


def test_full_volume_is_not_reported_as_a_refused_token(tmp_path, monkeypatch):
    monkeypatch.setattr(nvt, "SINGLE_PUT_MAX", 10)
    monkeypatch.setattr(nvt, "DEFAULT_PART_SIZE", 8)
    fake = FakeS3()
    src = tmp_path / "big.bin"
    src.write_bytes(b"x" * 11)

    def full(**kwargs):
        raise _client_error("QuotaExceeded", 403, "CompleteMultipartUpload")

    fake.complete_multipart_upload = full
    transfer = nvt._Transfer(
        fake,
        "bucket-1",
        "https://g1",
        1,
        None,
        state_dir=tmp_path / "state",
        explain=gvt._explained,
    )
    with pytest.raises(gvt.GlobalVolumeTransferError, match="volume is full") as raised:
        transfer.upload(src, "big.bin")
    assert "session token" not in str(raised.value)
    assert "rp volume rm --global" in str(raised.value)


# --------------------------------------------------------- session tokens


def test_transfer_runs_on_the_session_token(graphql, monkeypatch):
    # aws credentials in the environment or a profile must not replace the token
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "aws_env")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws_env")
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_CONFIG_FILE"):
        monkeypatch.delenv(name, raising=False)
    graphql.return_value = _answer(MINT, TOKEN)
    transfer = gvt._make_transfer("gv1", "WRITE", 4, None, user_agent=APPS_USER_AGENT)
    assert _variables(graphql) == [
        {"input": {"bucketId": "gv1", "access": "WRITE", "ttlSeconds": 3600}}
    ]
    assert (transfer.bucket, transfer.endpoint) == ("bucket-1", TOKEN["endpointUrl"])
    assert transfer.client.meta.region_name == "auto"
    assert transfer.client.meta.config.s3 == {"addressing_style": "path"}
    # the token request and storage requests both name the caller
    assert graphql.call_args.kwargs["user_agent"] == APPS_USER_AGENT
    assert transfer.client.meta.config.user_agent_extra == APPS_USER_AGENT
    url = transfer.client.generate_presigned_url(
        "get_object", Params={"Bucket": "bucket-1", "Key": "a.bin"}
    )
    assert url.startswith("https://g1.storage.example/bucket-1/a.bin?")
    assert "security-token=session-token" in url.lower()
    assert "tid_key" in url and "aws_env" not in url


def test_token_is_minted_again_before_it_expires(graphql):
    graphql.side_effect = [
        _token(5),  # inside botocore's refresh window
        _token(60, accessKeyId="tid_fresh", sessionToken="fresh-token"),
    ]
    transfer = gvt._make_transfer("gv1", "READ", 4, None)
    url = transfer.client.generate_presigned_url(
        "get_object", Params={"Bucket": "bucket-1", "Key": "a.bin"}
    )
    assert "security-token=fresh-token" in url.lower()
    assert "tid_fresh" in url and "tid_key" not in url
    assert [v["input"]["access"] for v in _variables(graphql)] == ["READ", "READ"]


def test_refresh_onto_another_bucket_fails(graphql):
    graphql.side_effect = [_token(5), _token(60, bucketName="bucket-2")]
    with pytest.raises(gvt.GlobalVolumeTransferError, match="location changed"):
        transfer = gvt._make_transfer("gv1", "WRITE", 4, None)
        transfer.client.generate_presigned_url(
            "get_object", Params={"Bucket": "bucket-1", "Key": "a.bin"}
        )


def test_rerun_on_a_new_token_sends_only_missing_parts(graphql, tmp_path, monkeypatch):
    monkeypatch.setattr(nvt, "SINGLE_PUT_MAX", 10)
    monkeypatch.setattr(nvt, "DEFAULT_PART_SIZE", 8)
    graphql.return_value = _answer(MINT, TOKEN)
    fake = FakeS3()
    src = tmp_path / "big.bin"
    src.write_bytes(bytes(range(40)))  # 5 parts of 8 bytes

    def upload():
        transfer = gvt._make_transfer("gv1", "WRITE", 1, None)
        transfer.client = fake
        transfer.state_dir = tmp_path / "state"
        return transfer.upload(src, "big.bin")

    fake.fail = lambda op, kw: (
        _client_error("SlowDown", 503)
        if op == "upload_part" and kw["PartNumber"] == 5
        else None
    )
    with pytest.raises(ClientError):
        upload()
    fake.fail = None
    fake.calls.clear()
    assert upload()["files_transferred"] == 1
    assert [kw["PartNumber"] for kw in fake.ops("upload_part")] == [5]
    assert fake.objects["big.bin"][0] == src.read_bytes()
    assert graphql.call_count == 2


# ------------------------------------------------------------ GlobalVolume


def test_resolve_volume_by_name_or_id():
    calls = []

    async def listing(path, collection, **kwargs):
        calls.append((path, collection))
        return [{"id": "gv1", "name": "models"}, {"id": "gv2", "name": "data"}]

    with patch("runpod.api.rest.run_rest_paginated_request_async", listing):
        assert gvt._resolve_volume("data") == "gv2"
        assert gvt._resolve_volume("gv1") == "gv1"
        with pytest.raises(gvt.GlobalVolumeTransferError, match="no global volume"):
            gvt._resolve_volume("other")
    assert calls[0] == ("/v2/global-volumes", "globalVolumes")


def test_global_volume_methods_resolve_once_and_delegate(monkeypatch):
    resolved, made = [], []
    fake_transfer = type(
        "T",
        (),
        {
            "upload": lambda self, local, remote: ("up", local, remote),
            "download": lambda self, remote, local: ("down", remote, local),
        },
    )()
    monkeypatch.setattr(
        gvt,
        "_resolve_volume",
        lambda ref, user_agent: resolved.append((ref, user_agent)) or "gv1",
    )
    monkeypatch.setattr(
        gvt,
        "_make_transfer",
        lambda *args, user_agent: made.append((*args, user_agent)) or fake_transfer,
    )
    volume = runpod.GlobalVolume("models")
    assert volume.upload("x", "y", concurrency=2) == ("up", Path("x"), "y")
    assert volume.download("y/", "out/") == ("down", "y/", "out/")
    # the whole volume lands in a folder named for its id, not its bucket
    assert volume.download("/") == ("down", "/", "gv1")
    assert made == [
        ("gv1", "WRITE", 2, None, False, APPS_USER_AGENT),
        ("gv1", "READ", 4, None, False, APPS_USER_AGENT),
        ("gv1", "READ", 4, None, False, APPS_USER_AGENT),
    ]
    assert resolved == [("models", APPS_USER_AGENT)]
