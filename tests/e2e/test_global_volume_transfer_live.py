"""live round trip through a global volume on a session token.

creates a global volume and deletes it afterwards, so it only runs when
asked for: set RUNPOD_E2E_VOLUMES=1 together with RUNPOD_API_KEY, for an
account with file access on global volumes.
"""

import os
import uuid

import pytest

import runpod
import runpod.global_volume_transfer as gvt
from runpod.api.rest import run_rest_request
from tests.e2e.test_network_volume_transfer_live import _sha256

pytestmark = pytest.mark.skipif(
    os.environ.get("RUNPOD_E2E_VOLUMES") != "1" or not os.environ.get("RUNPOD_API_KEY"),
    reason="set RUNPOD_E2E_VOLUMES=1 and RUNPOD_API_KEY",
)


@pytest.fixture
def volume():
    created = run_rest_request(
        "POST",
        "/v2/global-volumes",
        json={"name": f"e2e-transfer-{uuid.uuid4().hex[:8]}"},
    )
    try:
        yield runpod.GlobalVolume(created["id"], create=False)
    finally:
        run_rest_request("DELETE", f"/v2/global-volumes/{created['id']}")


def test_round_trip_ls_rm_then_rerun_skips(volume, tmp_path):
    big = tmp_path / "up" / "big.bin"
    big.parent.mkdir()
    # over the 64 MiB single-request limit, so the upload is multipart and the
    # download is chunked
    big.write_bytes(os.urandom(70 * 1024 * 1024))
    folder = tmp_path / "up" / "folder"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.txt").write_text("a")
    (folder / "sub" / "b.txt").write_text("b")

    assert volume.upload(big, "e2e/big.bin")["files_transferred"] == 1
    assert volume.upload(folder, "e2e/folder")["files_transferred"] == 2

    down = tmp_path / "down"
    volume.download("e2e/big.bin", down / "big.bin")
    volume.download("e2e/folder/", str(down / "folder"))
    assert _sha256(down / "big.bin") == _sha256(big)
    assert (down / "folder" / "sub" / "b.txt").read_text() == "b"

    # a rerun finds everything unchanged in both directions
    assert volume.upload(folder, "e2e/folder")["files_skipped"] == 2
    assert volume.download("e2e/folder/", str(down / "folder"))["files_skipped"] == 2

    volume_id = volume._volume_id()
    listed = gvt.list_files(volume_id, "e2e/folder")
    assert {(f["path"], f["type"]) for f in listed} == {
        ("e2e/folder/a.txt", "file"),
        ("e2e/folder/sub/", "directory"),
    }
    every_file = gvt.list_files(volume_id, "e2e", recursive=True)
    assert sorted(f["path"] for f in every_file) == [
        "e2e/big.bin",
        "e2e/folder/a.txt",
        "e2e/folder/sub/b.txt",
    ]

    assert gvt.delete_files(volume_id, "e2e/folder/sub/b.txt") == 1
    assert gvt.delete_files(volume_id, "e2e/", recursive=True) >= 2
    assert gvt.list_files(volume_id, "", recursive=True) == []
