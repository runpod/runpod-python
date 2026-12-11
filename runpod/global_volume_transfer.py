"""files on global volumes: listing, deletes, and resumable transfers.

listing and deletes are runpod api calls made with the api key. uploads and
downloads mint a short-lived s3 session token for the volume (write access
for uploads, read access for downloads) and run through the transfer engine
in network_volume_transfer, so unchanged files are skipped and an
interrupted transfer resumes on re-run as it does on a network volume. the
token is minted again before it expires. call transfers through
GlobalVolume.upload and GlobalVolume.download.
"""

from typing import Any

import aiohttp
from requests import RequestException

from runpod import error
from runpod.api.graphql import run_graphql_query
from runpod.user_agent import USER_AGENT

from . import network_volume_transfer as nvt
from ._volume_transfer_utils import NetworkVolumeTransferError

# botocore refreshes credentials 15 minutes before they expire, so a token
# has to live well beyond that
TOKEN_TTL_SECONDS = 3600
# every delete call that reports more left should have removed something;
# this many calls in a row that remove nothing stop the loop
MAX_IDLE_DELETES = 2

_LIST_FILES = """
query globalVolumeFiles($input: GlobalStoreBucketGetFilesInput!, $pagination: PaginationInput) {
    globalStoreBucketGetFiles(input: $input, pagination: $pagination) {
        edges { path type size modifiedAt }
        pagination { hasNextPage nextCursor }
    }
}
"""

_DELETE_FILES = """
mutation deleteGlobalVolumeFiles($input: GlobalStoreBucketDeleteFilesInput!) {
    globalStoreBucketDeleteFiles(input: $input) { deletedCount hasMore }
}
"""

_CREATE_SESSION_TOKEN = """
mutation createGlobalVolumeSessionToken($input: GlobalStoreBucketCreateSessionTokenInput!) {
    globalStoreBucketCreateSessionToken(input: $input) {
        accessKeyId secretAccessKey sessionToken endpointUrl bucketName region expiresAt
    }
}
"""

# api error codes with a message that says more than the api's own
_CODE_MESSAGES = {
    "UNAUTHORIZED": (
        "the api key is not allowed to do this: listing and downloads need "
        "read access to the volume, uploads and deletes need write access"
    ),
}


class GlobalVolumeTransferError(NetworkVolumeTransferError):
    """a global volume file operation failed."""


def _graphql(
    query: str, variables: dict[str, Any], user_agent: str = USER_AGENT
) -> dict[str, Any]:
    try:
        response = run_graphql_query(query, variables=variables, user_agent=user_agent)
        return response["data"]
    except error.AuthenticationError as exc:
        raise GlobalVolumeTransferError(error.auth_hint()) from exc
    except error.QueryError as exc:
        first = exc.errors[0] if exc.errors else {}
        code = (first.get("extensions") or {}).get("code", "")
        message = _CODE_MESSAGES.get(code)
        raise GlobalVolumeTransferError(
            f"{message}: {exc}" if message else str(exc)
        ) from exc
    except RequestException as exc:
        raise GlobalVolumeTransferError(
            f"could not reach the runpod api: {exc}", resumable=True
        ) from exc


def _resolve_volume(reference: str, *, user_agent: str = USER_AGENT) -> str:
    """the id of the global volume with this id or name."""
    from runpod.apps.utils.lookup import (  # pylint: disable=import-outside-toplevel
        find_by_id_or_name,
    )

    try:
        volumes = nvt._list_volumes("global", user_agent=user_agent)
    except error.RunPodError as exc:
        raise GlobalVolumeTransferError(str(exc)) from exc
    except (aiohttp.ClientError, OSError, TimeoutError) as exc:
        raise GlobalVolumeTransferError(
            f"could not reach the runpod api: {exc}", resumable=True
        ) from exc
    record = find_by_id_or_name(
        volumes, reference, noun="global volumes", error=GlobalVolumeTransferError
    )
    if record is None:
        raise GlobalVolumeTransferError(
            f"no global volume named {reference!r}: pass a volume id or name "
            "(see `rp volume list --global`)"
        )
    return record["id"]


def list_files(
    volume_id: str, path: str = "", recursive: bool = False
) -> list[dict[str, Any]]:
    """the files and folders directly under `path`, or with `recursive`
    every file below it, as {path, type, size, modifiedAt}. type is "file"
    or "directory"; a directory's size and modifiedAt are None."""
    prefix = path.lstrip("/")
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    found: list[dict[str, Any]] = []
    cursor = None
    seen = set()
    while True:
        page = _graphql(
            _LIST_FILES,
            {
                "input": {
                    "bucketId": volume_id,
                    "path": prefix,
                    "recursive": recursive,
                },
                "pagination": {"cursor": cursor},
            },
        )["globalStoreBucketGetFiles"]
        found.extend(
            {
                "path": edge["path"],
                "type": edge["type"].lower(),
                # the api sends sizes as floats: they overflow graphql's Int
                "size": None if edge["size"] is None else int(edge["size"]),
                "modifiedAt": edge["modifiedAt"],
            }
            for edge in page["edges"]
        )
        if not page["pagination"]["hasNextPage"]:
            return found
        cursor = page["pagination"]["nextCursor"]
        if not cursor or cursor in seen:
            raise GlobalVolumeTransferError(
                "the file listing returned a missing or repeated cursor"
            )
        seen.add(cursor)


def delete_files(volume_id: str, path: str, recursive: bool = False) -> int:
    """delete a file, or with `recursive` a folder and everything under it,
    and return the number of objects removed. one call removes a bounded
    batch, so this calls again while more remain."""
    variables = {
        "input": {
            "bucketId": volume_id,
            "path": path.lstrip("/"),
            "recursive": recursive,
        }
    }
    deleted = idle = 0
    while True:
        try:
            result = _graphql(_DELETE_FILES, variables)["globalStoreBucketDeleteFiles"]
        except GlobalVolumeTransferError as exc:
            if not deleted:
                raise
            raise GlobalVolumeTransferError(
                f"deleted {deleted} object(s) under {path}, then: {exc}",
                resumable=exc.resumable,
            ) from exc
        deleted += result["deletedCount"]
        if not result["hasMore"]:
            return deleted
        idle = 0 if result["deletedCount"] else idle + 1
        if idle == MAX_IDLE_DELETES:
            raise GlobalVolumeTransferError(
                f"the api stopped deleting under {path} with objects left "
                f"({deleted} deleted)",
                resumable=True,
            )


def _explained(exc: BaseException) -> NetworkVolumeTransferError | None:
    """a clearer error for a full volume or a refused session token, or None."""
    code, status = nvt._error(exc)
    if code == "QuotaExceeded":
        # runpod answers 403, but the token is fine: the volume is full
        return GlobalVolumeTransferError(
            "the global volume is full. free space with "
            "`rp volume rm --global <volume> <path>` and re-run to resume: "
            f"{exc}"
        )
    if status not in (401, 403) and code not in nvt._REJECTED_KEY_CODES:
        return None
    return GlobalVolumeTransferError(
        f"the volume's storage refused the session token ({status or code}): {exc}"
    )


def _session_token(volume_id: str, access: str, user_agent: str) -> dict[str, Any]:
    return _graphql(
        _CREATE_SESSION_TOKEN,
        {
            "input": {
                "bucketId": volume_id,
                "access": access,
                "ttlSeconds": TOKEN_TTL_SECONDS,
            }
        },
        user_agent,
    )["globalStoreBucketCreateSessionToken"]


def _credentials(token: dict[str, Any]) -> dict[str, str]:
    """a token in the form botocore's refreshable credentials take."""
    return {
        "access_key": token["accessKeyId"],
        "secret_key": token["secretAccessKey"],
        "token": token["sessionToken"],
        "expiry_time": token["expiresAt"],
    }


class _TokenProvider:
    """the only entry in the session's credential chain, so no aws
    credentials from the environment or a profile are used."""

    METHOD = "runpod-session-token"

    def __init__(self, credentials: Any):
        self.credentials = credentials

    def load(self) -> Any:
        return self.credentials


def _make_transfer(
    volume_id: str,
    access: str,
    concurrency: int,
    progress: nvt.Progress | None,
    force: bool = False,
    *,
    user_agent: str = USER_AGENT,
) -> nvt._Transfer:
    """a transfer to the global volume with this id on a session token with
    `access` ("READ" or "WRITE"). backs GlobalVolume.upload and
    GlobalVolume.download."""
    # pylint: disable=import-outside-toplevel
    import boto3
    import botocore.session
    from botocore.credentials import CredentialResolver, RefreshableCredentials

    token = _session_token(volume_id, access, user_agent)
    location = (token["endpointUrl"], token["bucketName"])

    def refresh() -> dict[str, str]:
        fresh = _session_token(volume_id, access, user_agent)
        if (fresh["endpointUrl"], fresh["bucketName"]) != location:
            raise GlobalVolumeTransferError(
                "the volume's storage location changed during the transfer",
                resumable=True,
            )
        return _credentials(fresh)

    credentials = RefreshableCredentials.create_from_metadata(
        _credentials(token), refresh, _TokenProvider.METHOD
    )
    core = botocore.session.get_session()
    core.register_component(
        "credential_provider", CredentialResolver([_TokenProvider(credentials)])
    )
    concurrency = max(1, int(concurrency))
    client = boto3.session.Session(botocore_session=core).client(
        "s3",
        region_name=token["region"],
        endpoint_url=token["endpointUrl"],
        config=nvt._client_config(concurrency, user_agent=user_agent),
    )
    transfer = nvt._Transfer(
        client,
        token["bucketName"],
        token["endpointUrl"],
        concurrency,
        progress,
        force=force,
        explain=_explained,
    )
    client.meta.events.register("before-send.s3", transfer._stop_before_send)
    return transfer
