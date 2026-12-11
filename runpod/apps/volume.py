"""storage resources and their execution-specific mount bindings."""

import json
import logging
import os
from abc import ABC, abstractmethod
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any

from ..user_agent import APPS_USER_AGENT
from .errors import AppError
from .utils.client import default_client
from .utils.events import emit
from .utils.lookup import find_by_id_or_name

log = logging.getLogger(__name__)

DEFAULT_SIZE_GB = 50
ENDPOINT_MOUNT_PATH = PurePosixPath("/runpod-volume")


class VolumeError(AppError):
    pass


class Volume(ABC):
    """a storage reference, independent of its attachment to a worker."""

    def __init__(self, reference: str):
        if not isinstance(reference, str) or not reference.strip():
            raise VolumeError("volume reference must be a non-empty string")
        self._reference = reference

    @property
    @abstractmethod
    def kind(self) -> str:
        """the storage backend for this reference."""

    @property
    def reference(self) -> str:
        return self._reference

    @property
    def path(self) -> Path:
        """the unique mount path for this volume in the current worker."""
        _bind_mounts_from_env()
        paths = _mount_bindings.get((self.kind, self.reference), ())
        if not paths:
            raise VolumeError(
                f"{self.kind} volume {self.reference!r} is not mounted "
                "in the current execution"
            )
        if len(paths) != 1:
            raise VolumeError(
                f"{self.kind} volume {self.reference!r} has multiple mounts; "
                "use an explicit mount path"
            )
        return paths[0]


class NetworkVolume(Volume):
    """a network volume resolved by name or id, with datacenter placement."""

    kind = "network"

    def __init__(
        self,
        name: str,
        *,
        size: int = DEFAULT_SIZE_GB,
        datacenter: str | None = None,
        create: bool = True,
    ):
        super().__init__(name)
        self.size = size
        self.datacenter = datacenter
        self.create = create
        self._s3_locations: dict[str | None, tuple[str, str, str]] = {}
        self._user_agent = APPS_USER_AGENT

    @property
    def name(self) -> str:
        return self.reference

    def __repr__(self) -> str:
        return f"<NetworkVolume {self.name!r} size={self.size}GB>"

    def _s3_location(self, endpoint_url: str | None = None) -> tuple[str, str, str]:
        """the volume's id, datacenter, and s3 endpoint, looked up once per
        instance and endpoint override. safe across threads: each call
        returns the location for its own endpoint_url."""
        location = self._s3_locations.get(endpoint_url)
        if location is None:
            from runpod import network_volume_transfer as nvt

            location = nvt._locate(
                self.reference, endpoint_url, user_agent=self._user_agent
            )
            self._s3_locations[endpoint_url] = location
        return location

    def upload(
        self,
        local_path,
        remote_path: str | None = None,
        *,
        access_key: str | None = None,
        secret_key: str | None = None,
        concurrency: int = 4,
        progress=None,
        force: bool = False,
        endpoint_url: str | None = None,
    ) -> dict[str, int]:
        """upload a file or folder to this volume through its s3 api.

        the volume must exist; it is found by id or name with the runpod
        api key, which also gives its datacenter. `remote_path` defaults to
        the local basename. a folder's contents go under `remote_path/`. for
        a file, a `remote_path` ending in "/" keeps the local file name.
        unchanged files (same size, remote not older, in whole seconds) are
        skipped unless `force`, and an interrupted multipart upload resumes
        on re-run.

        s3 keys come from the arguments, RUNPOD_S3_ACCESS_KEY and
        RUNPOD_S3_SECRET_KEY, or the saved s3_access_key/s3_secret_key in
        ~/.runpod/config.toml. `progress(event, path, nbytes)` receives
        "start", "advance", "reuse", "skip", and "done" events.

        returns {files_transferred, files_skipped, bytes_transferred}.
        """
        from runpod import network_volume_transfer as nvt

        transfer = nvt._make_transfer(
            self.reference,
            access_key,
            secret_key,
            endpoint_url,
            concurrency,
            progress,
            force,
            location=self._s3_location(endpoint_url),
            user_agent=self._user_agent,
        )
        return transfer.upload(Path(local_path), remote_path)

    def download(
        self,
        remote_path: str,
        local_path=None,
        *,
        access_key: str | None = None,
        secret_key: str | None = None,
        concurrency: int = 4,
        progress=None,
        force: bool = False,
        endpoint_url: str | None = None,
    ) -> dict[str, int]:
        """download a file or folder from this volume through its s3 api.

        a `remote_path` ending in "/" (or one that only exists as a prefix)
        is a folder. `local_path` defaults to the remote basename; one
        ending in "/" is a folder to download into. local files of the same
        size and not older than the remote copy are skipped (downloads stamp
        the remote time on the file) unless `force`, and partial downloads
        resume on re-run. keys and `progress` work as in `upload`.

        returns {files_transferred, files_skipped, bytes_transferred}.
        """
        from runpod import network_volume_transfer as nvt

        transfer = nvt._make_transfer(
            self.reference,
            access_key,
            secret_key,
            endpoint_url,
            concurrency,
            progress,
            force,
            location=self._s3_location(endpoint_url),
            user_agent=self._user_agent,
        )
        # passed through as given: Path() would drop a trailing "/"
        return transfer.download(remote_path, local_path)


class GlobalVolume(Volume):
    """a global volume resolved by name or id without datacenter placement."""

    kind = "global"

    def __init__(self, name: str, *, create: bool = True):
        super().__init__(name)
        self.create = create
        self._id: str | None = None
        self._user_agent = APPS_USER_AGENT

    @property
    def name(self) -> str:
        return self.reference

    def __repr__(self) -> str:
        return f"<GlobalVolume {self.name!r}>"

    def _volume_id(self) -> str:
        """the volume's id, looked up once per instance."""
        if self._id is None:
            from runpod import global_volume_transfer as gvt

            self._id = gvt._resolve_volume(self.reference, user_agent=self._user_agent)
        return self._id

    def upload(
        self,
        local_path,
        remote_path: str | None = None,
        *,
        concurrency: int = 4,
        progress=None,
        force: bool = False,
    ) -> dict[str, int]:
        """upload a file or folder to this volume.

        the volume must exist; it is found by id or name with the runpod
        api key, which also mints the short-lived s3 session token the
        upload runs on. no s3 keys are needed. paths, skipping, resume and
        `progress` work as in NetworkVolume.upload.

        returns {files_transferred, files_skipped, bytes_transferred}.
        """
        from runpod import global_volume_transfer as gvt

        transfer = gvt._make_transfer(
            self._volume_id(),
            "WRITE",
            concurrency,
            progress,
            force,
            user_agent=self._user_agent,
        )
        return transfer.upload(Path(local_path), remote_path)

    def download(
        self,
        remote_path: str,
        local_path=None,
        *,
        concurrency: int = 4,
        progress=None,
        force: bool = False,
    ) -> dict[str, int]:
        """download a file or folder from this volume on a read-only
        session token. paths, skipping, resume and `progress` work as in
        NetworkVolume.download; the whole volume ("" or "/") goes to a
        folder named for the volume id unless `local_path` is given.

        returns {files_transferred, files_skipped, bytes_transferred}.
        """
        from runpod import global_volume_transfer as gvt

        if local_path is None and not remote_path.strip("/"):
            local_path = self._volume_id()
        transfer = gvt._make_transfer(
            self._volume_id(),
            "READ",
            concurrency,
            progress,
            force,
            user_agent=self._user_agent,
        )
        # passed through as given: Path() would drop a trailing "/"
        return transfer.download(remote_path, local_path)


def _mount_path(path: str) -> str:
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path.startswith("//")
        or "\0" in path
        or ".." in PurePosixPath(path).parts
    ):
        raise VolumeError("mount paths must be absolute paths without '..'")
    return str(PurePosixPath(path))


def normalize_mounts(mounts: Mapping[str, Volume] | None) -> dict[str, Volume]:
    """copy and normalize an explicit path-to-volume mapping."""
    if mounts is None:
        return {}
    if not isinstance(mounts, Mapping):
        raise VolumeError("mounts must map absolute paths to volume objects")
    normalized = {}
    for path, volume in mounts.items():
        path = _mount_path(path)
        if not isinstance(volume, Volume):
            raise VolumeError("mounts require NetworkVolume or GlobalVolume references")
        if path in normalized:
            raise VolumeError(f"duplicate mount path {path!r}")
        normalized[path] = volume
    return normalized


_mount_bindings: Mapping[tuple[str, str], tuple[Path, ...]] = MappingProxyType({})
_mounts_configured = False


def _bind_mounts_from_env() -> None:
    """bind mounts from RUNPOD_MOUNTS unless the worker runtime already did.

    the runtime calls _configure_mounts before user code, but images
    released before that hook never do. deployed workers run this
    vendored package, so reading the provisioning env here keeps
    vol.path working on those images. no-op without the env.
    """
    if _mounts_configured:
        return
    raw = os.environ.get("RUNPOD_MOUNTS")
    if not raw:
        return
    try:
        bindings = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise VolumeError("RUNPOD_MOUNTS must contain a valid JSON array") from exc
    _configure_mounts(bindings)


def _configure_mounts(bindings: list[dict[str, str]]) -> None:
    """install resolved mounts for this worker before importing user code."""
    if not isinstance(bindings, list):
        raise VolumeError("worker mount bindings must be a list")
    resolved = {}
    for binding in bindings:
        if not isinstance(binding, Mapping):
            raise VolumeError("worker mount bindings must be objects")
        kind = binding.get("kind")
        reference = binding.get("reference")
        volume_id = binding.get("id")
        if kind not in ("network", "global") or any(
            not isinstance(value, str) or not value.strip()
            for value in (reference, volume_id)
        ):
            raise VolumeError("worker mount bindings require kind, reference, and id")
        path = Path(_mount_path(binding.get("path")))
        for key in ((kind, reference), (kind, volume_id)):
            paths = resolved.setdefault(key, [])
            if path not in paths:
                paths.append(path)
    global _mount_bindings, _mounts_configured
    # publish the bindings before the flag: a thread that sees the flag
    # must not read the previous, empty bindings
    _mount_bindings = MappingProxyType(
        {key: tuple(paths) for key, paths in resolved.items()}
    )
    _mounts_configured = True


class VolumeResolver:
    """resolve storage references once per provisioning run."""

    def __init__(self, api=None, events: object | None = None):
        self._api = api
        self.events = events
        self._resolved: dict[tuple[str, str], dict[str, Any]] = {}
        self.created_volumes: list[dict[str, str]] = []
        self._planned: dict[tuple[str, str], tuple[dict[str, Any], list]] = {}
        self._stock = None
        self._volume_datacenters: set[str] | None = None

    async def _client(self):
        self._api = default_client(self._api)
        return self._api

    async def resolve(
        self, volume: Volume, specs: list | None = None
    ) -> dict[str, Any]:
        """resolve a reference, applying app placement to network storage."""
        specs = specs or []
        for spec in specs:
            spec.validate()
        key = (volume.kind, volume.reference)
        cached = self._resolved.get(key)
        if cached is not None:
            return cached
        planned, sharing = self._planned.get(key, (None, []))
        if planned is None or "id" not in planned:
            planned = await self._plan(
                volume, sharing + [spec for spec in specs if spec not in sharing]
            )
        if "id" in planned:
            self._resolved[key] = planned
            return planned
        client = await self._client()
        if isinstance(volume, GlobalVolume):
            record = await client.create_global_volume(name=volume.name)
            self.created_volumes.append(
                {"kind": volume.kind, "name": volume.name, "id": record["id"]}
            )
            log.info("created global volume %s (%s)", volume.name, record["id"])
        else:
            dc = planned["dataCenterId"]
            record = await client.create_network_volume(
                name=volume.name, size=volume.size, data_center_id=dc
            )
            self.created_volumes.append(
                {"kind": volume.kind, "name": volume.name, "id": record["id"]}
            )
            emit(self.events, "volume_created", volume.name, volume.size, dc)
            log.info(
                "created volume %s (%s, %dGB, %s)",
                volume.name,
                record["id"],
                volume.size,
                dc,
            )
        resolved = {"id": record["id"], **planned}
        self._resolved[key] = resolved
        return resolved

    async def preflight(
        self, specs: list, *, keys: set[tuple[str, str]] | None = None
    ) -> None:
        """plan selected volumes and their sharing constraints before provisioning."""
        volumes = {}
        for spec in specs:
            if keys is not None and not any(
                (volume.kind, volume.reference) in keys
                for volume in (spec.mounts or {}).values()
            ):
                continue
            spec.validate()
            for volume in spec.mounts.values():
                key = (volume.kind, volume.reference)
                if keys is not None and key not in keys:
                    continue
                if key not in volumes:
                    volumes[key] = (volume, [])
                volumes[key][1].append(spec)
        planned = {}
        self._planned = {}
        for key, (volume, sharing) in volumes.items():
            planned[key] = (await self._plan(volume, sharing), sharing)
        self._planned = planned

    async def _plan(self, volume: Volume, specs: list) -> dict[str, Any]:
        if not isinstance(volume, (GlobalVolume, NetworkVolume)):
            raise VolumeError(f"unsupported volume type {type(volume).__name__}")
        key = (volume.kind, volume.reference)
        references = [volume] + [
            ref
            for spec in specs
            for ref in spec.mounts.values()
            if (ref.kind, ref.reference) == key
        ]
        create = all(ref.create for ref in references)
        cached = self._resolved.get(key)
        if isinstance(volume, GlobalVolume):
            if cached is not None:
                return cached
            client = await self._client()
            record = find_by_id_or_name(
                await client.list_global_volumes(),
                volume.name,
                noun="global volumes",
                error=VolumeError,
            )
            if record is None:
                if not create:
                    raise VolumeError(
                        f"global volume '{volume.name}' not found and create=False"
                    )
                return {}
            return {"id": record["id"]}
        client = await self._client()
        if cached is not None:
            record = {"id": cached["id"], "dataCenter": cached["dataCenterId"]}
        else:
            existing = await client.list_network_volumes()
            record = find_by_id_or_name(
                existing, volume.name, noun="volumes", error=VolumeError
            )
        if record is None and not create:
            raise VolumeError(f"volume '{volume.name}' not found and create=False")

        dc = record["dataCenter"] if record is not None else volume.datacenter
        if record is None:
            from .datacenter import datacenter_id

            pins = {
                datacenter_id(ref.datacenter) for ref in references if ref.datacenter
            }
            if len(pins) > 1:
                raise VolumeError(
                    f"volume '{volume.name}' has conflicting datacenter pins: "
                    + ", ".join(sorted(pins))
                )
            dc = next(iter(pins), None)
            if not specs and not dc:
                raise VolumeError(
                    f"creating network volume {volume.name!r} requires a datacenter "
                    "when no app placement constraints are available"
                )
            if self._volume_datacenters is None:
                try:
                    self._volume_datacenters = await client.network_volume_datacenters()
                except Exception as exc:
                    raise VolumeError(
                        f"cannot determine network volume support for '{volume.name}': "
                        f"datacenter catalog lookup failed: {exc}"
                    ) from exc
            if dc and dc not in self._volume_datacenters:
                raise VolumeError(
                    f"cannot create network volume '{volume.name}' in {dc}: "
                    "datacenter does not support network volumes"
                )
        if specs:
            from .datacenter import DEFAULT_DATACENTERS
            from .placement import StockMap, _hardware_keys, solve_placement

            if self._stock is None:
                self._stock = StockMap(client)
            await self._stock.fetch(
                [k for spec in specs for k in _hardware_keys(spec)],
                datacenters={
                    location
                    for spec in specs
                    for location in (
                        spec.datacenter or ([dc] if dc else DEFAULT_DATACENTERS)
                    )
                },
            )
            dc = solve_placement(
                specs,
                self._stock,
                volume_name=volume.name,
                volume_datacenters=self._volume_datacenters or set(),
                volume_dc=dc if record is None else None,
                existing_dc=dc if record is not None else None,
            )

        if record is not None:
            return {"id": record["id"], "dataCenterId": dc}
        return {"dataCenterId": dc}

    async def resolve_mounts(
        self, mounts: Mapping[str, Volume] | None, specs: list | None = None
    ) -> list[dict[str, str]]:
        """resolve explicit attachments without changing their volume objects."""
        bindings = []
        for path, volume in normalize_mounts(mounts).items():
            sharing = [
                spec
                for spec in specs or []
                if any(
                    (ref.kind, ref.reference) == (volume.kind, volume.reference)
                    for ref in spec.mounts.values()
                )
            ]
            resolved = await self.resolve(volume, sharing)
            bindings.append(
                {
                    "kind": volume.kind,
                    "reference": volume.reference,
                    "path": path,
                    **resolved,
                }
            )
        return bindings


def validate_mounts(mounts: Mapping[str, Volume], kind: str, is_cpu: bool) -> None:
    """validate the mount capabilities of the target execution environment."""
    paths = [PurePosixPath(path) for path in mounts]
    for index, path in enumerate(paths):
        if any(
            path.is_relative_to(other) or other.is_relative_to(path)
            for other in paths[:index]
        ):
            raise VolumeError("mount paths must not overlap")
    for volume_kind in ("network", "global"):
        if sum(volume.kind == volume_kind for volume in mounts.values()) > 1:
            raise VolumeError(f"resources support at most one {volume_kind} volume")
    if kind == "sandbox":
        reserved = PurePosixPath("/etc/resolv.conf")
        if any(
            path.is_relative_to(reserved) or reserved.is_relative_to(path)
            for path in paths
        ):
            raise VolumeError("sandbox mounts must not overlap /etc/resolv.conf")
    if kind in ("queue", "api") and mounts:
        if len(mounts) != 1 or next(iter(mounts)) != str(ENDPOINT_MOUNT_PATH):
            raise VolumeError("endpoints support one volume mounted at /runpod-volume")
    if is_cpu and kind != "task" and any(
        isinstance(volume, GlobalVolume) for volume in mounts.values()
    ):
        raise VolumeError("global volumes require gpu compute")


def _bind_worker_mounts(
    payload: dict[str, Any], bindings: list[dict[str, str]]
) -> None:
    env = payload.setdefault("env", [])
    env[:] = [entry for entry in env if entry["key"] != "RUNPOD_MOUNTS"]
    env.append({"key": "RUNPOD_MOUNTS", "value": json.dumps(bindings)})


async def attach_pod_mounts(
    payload: dict[str, Any], spec, resolver: VolumeResolver, specs: list
) -> None:
    """attach task storage and supply the worker's resolved filesystem bindings."""
    validate_mounts(spec.mounts, spec.kind.value, spec.is_cpu)
    await resolver.preflight(
        specs, keys={(volume.kind, volume.reference) for volume in spec.mounts.values()}
    )
    bindings = await resolver.resolve_mounts(spec.mounts, specs)
    payload["volumeMounts"] = [
        {
            "volumeId": binding["id"],
            "volumeType": (
                "NETWORK_VOLUME"
                if binding["kind"] == "network"
                else "OBJECT_STORE_VOLUME"
            ),
            "mountPath": binding["path"],
        }
        for binding in bindings
    ]
    for binding in bindings:
        if binding["kind"] == "network":
            payload["dataCenterIds"] = [binding["dataCenterId"]]
    _bind_worker_mounts(payload, bindings)


async def attach_endpoint_volumes(
    payload: dict[str, Any], spec, resolver: VolumeResolver, app
) -> None:
    """attach endpoint storage at the platform mount path."""
    validate_mounts(spec.mounts, spec.kind.value, spec.is_cpu)
    bindings = await resolver.resolve_mounts(
        spec.mounts, [handle.spec for handle in app.resources.values()]
    )
    payload["networkVolumeIds"] = [
        {"networkVolumeId": binding["id"]}
        for binding in bindings
        if binding["kind"] == "network"
    ]
    payload["volumes"] = [
        {"volumeId": binding["id"], "volumeType": "OBJECT_STORE_VOLUME"}
        for binding in bindings
        if binding["kind"] == "global"
    ]
    for binding in bindings:
        if binding["kind"] == "network":
            payload["locations"] = binding["dataCenterId"]
    _bind_worker_mounts(payload.setdefault("template", {}), bindings)
