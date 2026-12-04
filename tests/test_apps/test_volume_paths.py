"""remote mount paths use posix semantics on every client platform."""

import importlib.util
import pathlib
from unittest.mock import AsyncMock

import pytest

from runpod.apps import volume


@pytest.fixture(params=[pathlib.PurePosixPath, pathlib.PureWindowsPath])
def volume_module(request, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "runpod.apps._volume_paths_test", volume.__file__
    )
    module = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as patch:
        patch.setattr(pathlib, "Path", request.param)
        spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("kind", ["queue", "api"])
@pytest.mark.parametrize("volume_type", ["NetworkVolume", "GlobalVolume"])
def test_endpoint_mounts_use_posix_paths(volume_module, kind, volume_type):
    reference = getattr(volume_module, volume_type)("data")
    mounts = volume_module.normalize_mounts({"/runpod-volume/": reference})

    volume_module.validate_mounts(mounts, kind, is_cpu=volume_type == "NetworkVolume")

    assert str(volume_module.ENDPOINT_MOUNT_PATH) == "/runpod-volume"
    assert mounts == {"/runpod-volume": reference}


@pytest.mark.parametrize("kind", ["queue", "api"])
@pytest.mark.parametrize("path", ["/models", "/runpod-volume/data"])
def test_endpoint_mounts_require_platform_path(volume_module, kind, path):
    mounts = volume_module.normalize_mounts({path: volume_module.NetworkVolume("data")})

    with pytest.raises(volume_module.VolumeError, match="endpoints support one volume"):
        volume_module.validate_mounts(mounts, kind, is_cpu=True)


@pytest.mark.parametrize("path", [r"\runpod-volume", r"C:\runpod-volume"])
def test_mounts_reject_windows_paths(volume_module, path):
    with pytest.raises(volume_module.VolumeError, match="mount paths must be absolute"):
        volume_module.normalize_mounts({path: volume_module.NetworkVolume("data")})


async def test_resolved_bindings_use_posix_paths(volume_module):
    reference = volume_module.NetworkVolume("data")
    resolver = volume_module.VolumeResolver()
    resolver.resolve = AsyncMock(return_value={"id": "nv-1", "dataCenterId": "EU-RO-1"})

    bindings = await resolver.resolve_mounts({"/runpod-volume/./": reference})

    assert bindings == [
        {
            "kind": "network",
            "reference": "data",
            "path": "/runpod-volume",
            "id": "nv-1",
            "dataCenterId": "EU-RO-1",
        }
    ]
