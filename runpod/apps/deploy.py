"""deploy pipeline: discovered apps -> manifest -> artifact -> activated build."""

import asyncio
import json
import logging
import os
import secrets
import shlex
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import aiohttp

from ..error import QueryError
from .api import AppsApiClient
from .app import App
from .build import (
    DEFAULT_PYTHON_VERSION,
    MAX_ARTIFACT_MB,
    BuildError,
    BuildResult,
    _artifact_resources,
    build_environment,
)
from .discovery import resolve_project, validate_apps
from .errors import (
    EndpointReconciliationError,
    InvalidResourceError,
    ScheduleNotSupported,
)
from .shim import runtime_launcher
from .source import iter_source_files
from .spec import ResourceKind
from .utils.events import emit

log = logging.getLogger(__name__)

MANIFEST_VERSION = 1
# hex bytes in the suffix that keeps new template names unique (6 chars)
TEMPLATE_TOKEN_BYTES = 3


def _module_path_for(fn, project_root: Path) -> str:
    """dotted import path for fn's file relative to the project root."""
    import inspect

    module = getattr(fn, "__module__", "") or ""
    try:
        source = Path(inspect.getfile(fn)).resolve()
        rel = source.relative_to(resolve_project(project_root).import_root)
    except (TypeError, ValueError, OSError):
        return module
    parts = list(rel.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) or module


@dataclass
class DeployResult:
    app_name: str
    build_id: str
    environment_id: str
    resources: list[str]
    endpoints: dict[str, str] = field(default_factory=dict)


SECRET_LIKE_ENV_SUFFIXES = ("_TOKEN", "_KEY", "_SECRET", "_PASSWORD")


def _warn_secret_like_plain_env(resource_name: str, env: dict[str, Any]) -> None:
    """warn when a secret-looking env name carries a literal value.

    literal values are stored in the endpoint or task definition as typed;
    runpod.Secret keeps the value encrypted until the worker boots.
    """
    from .secret import Secret

    for key, value in env.items():
        if isinstance(value, Secret):
            continue
        if key.upper().endswith(SECRET_LIKE_ENV_SUFFIXES):
            log.warning(
                "resource '%s' sets %s to a literal value; store it with "
                "`rp secret add` and reference it with runpod.Secret(...)",
                resource_name,
                key,
            )


def _without_env(manifest: dict[str, Any]) -> dict[str, Any]:
    """copy of a manifest with every resource's env removed.

    the packaged artifact never needs env: endpoints get it from their
    template and deployed tasks from the backend's task definition.
    """
    if "resources" not in manifest:
        return dict(manifest)
    resources = [
        {k: v for k, v in resource.items() if k != "env"}
        for resource in manifest["resources"]
    ]
    return {**manifest, "resources": resources}


def _validate_endpoint_env(env: dict[str, str]) -> None:
    reserved = {
        "RUNPOD_API_KEY",
        "RUNPOD_AI_API_KEY",
        "RUNPOD_ENDPOINT_ID",
        "RUNPOD_POD_ID",
        "RUNPOD_TASK_TOKEN",
        "RUNPOD_TASK_PORT",
        "FLASH_BUILD_ARTIFACT_PATH",
        "RUNPOD_RUNTIME_KIND",
        "RUNPOD_DEV_APP",
        "RUNPOD_DEV_RESOURCE",
        "RUNPOD_DEV_SESSION",
        "FLASH_APP_NAME",
        "FLASH_ENVIRONMENT",
        "FLASH_RESOURCE_NAME",
        "RUNPOD_BUILD_ID",
    }
    if conflicts := reserved.intersection(env):
        raise InvalidResourceError(
            "production endpoint env contains reserved runtime fields: "
            + ", ".join(sorted(conflicts))
        )


def build_manifest(
    app: App,
    project_root: Path,
    *,
    python_version: str = DEFAULT_PYTHON_VERSION,
) -> dict[str, Any]:
    """serialize an app's resources for the coordinator and workers."""
    validate_apps([app])
    resources = []

    for handle in app.resources.values():
        spec = handle.spec
        if spec.schedule:
            raise ScheduleNotSupported()

        if spec.kind in (ResourceKind.QUEUE, ResourceKind.API) and len(spec.name) < 3:
            raise InvalidResourceError(
                f"resource name '{spec.name}' is too short to deploy; "
                f"queue and api names must be at least 3 characters"
            )

        is_endpoint = spec.kind in (ResourceKind.QUEUE, ResourceKind.API)
        # endpoint env reaches workers through the endpoint template, so it
        # is never put into the manifest rather than stripped out afterward
        entry = spec.to_manifest(include_env=not is_endpoint)
        _warn_secret_like_plain_env(spec.name, spec.env or {})
        if is_endpoint:
            _validate_endpoint_env(spec.env or {})
        if spec.kind is ResourceKind.TASK:
            from .images import image_for_spec

            for key in entry.get("env", {}):
                normalized = key.strip().upper()
                if normalized.startswith(("RUNPOD_", "FLASH_")) or normalized in {
                    "PYTHONPATH",
                    "PYTHONHOME",
                    "LD_PRELOAD",
                }:
                    raise InvalidResourceError(
                        f"task '{spec.name}' env contains reserved runtime field {key!r}"
                    )
            for path in spec.mounts:
                mount_path = PurePosixPath(path)
                for reserved in (
                    "/root/.runpod",
                    "/runpod-volume",
                    "/proc",
                    "/sys",
                    "/dev",
                ):
                    reserved_path = PurePosixPath(reserved)
                    if (
                        mount_path == reserved_path
                        or mount_path in reserved_path.parents
                        or reserved_path in mount_path.parents
                    ):
                        raise InvalidResourceError(
                            f"task '{spec.name}' mount {path!r} overlaps "
                            f"reserved runtime path {reserved!r}"
                        )
            entry["imageName"] = image_for_spec(spec, python_version=python_version)
            entry["customImage"] = bool(spec.image)
            for mount, volume in zip(
                entry.get("mounts", []), spec.mounts.values(), strict=True
            ):
                mount["create"] = volume.create
                if volume.kind == "network":
                    mount["size"] = volume.size
                    if volume.datacenter is not None:
                        mount["datacenter"] = volume.datacenter

        fn = (
            getattr(handle, "_fn", None)
            or getattr(handle, "_cls", None)
            or getattr(handle, "__wrapped__", None)
        )

        if fn is not None:
            entry["module"] = _module_path_for(fn, project_root)
            entry["qualname"] = getattr(fn, "__qualname__", fn.__name__)
        resources.append(entry)

    manifest: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "app": app.name,
        "pythonVersion": python_version,
        "resources": resources,
    }

    return manifest


async def _prepare_task_resources(
    app: App,
    manifest: dict[str, Any],
    client: AppsApiClient,
    events=None,
    *,
    resolver=None,
) -> None:
    from .registry import resolve_registry_auth
    from .volume import VolumeResolver

    resolver = resolver or VolumeResolver(client, events=events)
    specs = [handle.spec for handle in app.resources.values()]
    for resource in manifest["resources"]:
        if resource["kind"] != "task":
            continue
        spec = app.resources[resource["name"]].spec
        bindings = await resolver.resolve_mounts(spec.mounts, specs)
        for mount, binding in zip(resource.get("mounts", []), bindings, strict=True):
            mount["id"] = binding["id"]
        registry_id = await resolve_registry_auth(spec.registry_auth, api=client)
        if registry_id:
            resource["registryAuth"] = registry_id


ENV_DIR_NAME = "env"


def package_project(
    project_root: Path,
    manifest: dict[str, Any],
    output: Path | None = None,
    env_dir: Path | None = None,
    *,
    include_project: bool = True,
) -> Path:
    """tar source + vendored env + manifest into a build artifact.

    layout inside the tarball:
        {source files}          project code, git-style ignore rules honored
        env/                    vendored site-packages tree
        runpod_manifest.json

    include_project=False packages the manifest alone. an app whose
    resources are all image queues uses it: those endpoints stay bound to
    the environment, which delivers the artifact to third-party images
    that never load it.
    """
    if output is None:
        output = Path(tempfile.mkdtemp()) / "artifact.tar.gz"

    project_root = project_root.resolve()
    project = resolve_project(project_root)
    source_prefix = project_root.relative_to(project.import_root)
    output_resolved = output.resolve()
    env_resolved = env_dir.resolve() if env_dir is not None else None
    excluded_paths = {output_resolved}
    if env_resolved is not None:
        excluded_paths.add(env_resolved)

    with tarfile.open(output, "w:gz", dereference=True) as tar:
        if include_project:
            for path in iter_source_files(project_root, excluded_paths=excluded_paths):
                rel = path.relative_to(project_root)
                tar.add(path, arcname=(source_prefix / rel).as_posix(), recursive=False)

        if include_project and env_resolved is not None and env_resolved.is_dir():
            for directory, dirs, files in os.walk(env_resolved, followlinks=False):
                root = Path(directory)
                dirs[:] = sorted(
                    name for name in dirs if not (root / name).is_symlink()
                )
                for name in sorted(files):
                    path = root / name
                    if (
                        path.is_symlink()
                        or not path.is_file()
                        or path == output_resolved
                    ):
                        continue
                    rel = path.relative_to(env_resolved).as_posix()
                    tar.add(path, arcname=f"{ENV_DIR_NAME}/{rel}", recursive=False)

        manifest_bytes = json.dumps(_without_env(manifest), indent=2).encode()
        info = tarfile.TarInfo(name="runpod_manifest.json")
        info.size = len(manifest_bytes)
        import io

        tar.addfile(info, io.BytesIO(manifest_bytes))

    return output


# gpu images have some hefty dependencies pre-installed
CPU_CONTAINER_DISK_GB = 10
GPU_CONTAINER_DISK_GB = 30


def _container_disk_gb(spec) -> int:
    if spec.container_disk_gb:
        return spec.container_disk_gb
    return CPU_CONTAINER_DISK_GB if spec.is_cpu else GPU_CONTAINER_DISK_GB


def _legacy_template_name(app: App, spec) -> str:
    """the fixed template name used before names carried a suffix."""
    return f"{app.name}-{spec.name}-template"


def _new_template_name(app: App, spec, token: str) -> str:
    """a template name for a newly created endpoint.

    template names are unique per owner, and a deleted endpoint keeps
    its template for a while before the platform removes it, so a fixed
    name fails when an app is redeployed soon after being deleted, or
    deployed to a second environment.
    """
    return f"{_legacy_template_name(app, spec)}-{token}"


def _deployed_endpoint_input(
    app: App,
    spec,
    environment_id: str,
    build_id: str,
    python_version: str,
    *,
    env_name: str | None = None,
    pool_members: dict[str, set[str]] | None = None,
    template_name: str | None = None,
) -> dict[str, Any]:
    """saveEndpoint payload for one deployed queue/api resource.

    template_name names the bound template; it defaults to the legacy
    fixed name (see reconcile_endpoints for why new endpoints vary it).

    the endpoint name must equal the resource name: sentinel
    resolution matches X-Flash-Endpoint against endpoint.name within
    the environment. binding via flashEnvironmentId is also what makes
    hosts deliver the build artifact to this endpoint's workers.
    """
    from .datacenter import CPU3_DATACENTERS, CPU5_DATACENTERS, DEFAULT_DATACENTERS
    from .images import image_for_spec
    from .secret import render_env

    spec.validate()
    resource_env = render_env(spec.env)
    _validate_endpoint_env(resource_env)
    template_env = {
        **resource_env,
        "FLASH_APP_NAME": app.name,
        "FLASH_ENVIRONMENT": env_name or app.env,
        "FLASH_RESOURCE_NAME": spec.name,
        "RUNPOD_BUILD_ID": build_id,
    }

    # nested tasks use the same runtime and sdk channels as the endpoint.
    # a prebuilt worker image runs neither, and a package spec can be a
    # credentialed private url, so the image never receives them
    runtime_keys = (
        ()
        if spec.image_only
        else (
            "RUNPOD_RUNTIME_TAG",
            "RUNPOD_RUNTIME_PACKAGE_SPEC",
            "RUNPOD_PACKAGE_SPEC",
        )
    )
    for key in runtime_keys:
        if value := os.environ.get(key):
            template_env.setdefault(key, value)

    if spec.max_concurrency > 1:
        template_env["RUNPOD_MAX_CONCURRENCY"] = str(spec.max_concurrency)
    if spec.kind is ResourceKind.API:
        template_env["PORT"] = "80"
        template_env["PORT_HEALTH"] = "80"

    payload: dict[str, Any] = {
        "name": spec.name,
        "flashEnvironmentId": environment_id,
        "workersMin": spec.workers[0],
        "workersMax": spec.workers[1],
        "idleTimeout": spec.idle_timeout,
        "scalerType": spec.effective_scaler_type,
        "scalerValue": spec.scaler_value,
        "executionTimeoutMs": spec.execution_timeout_ms,
        "template": {
            "name": template_name or _legacy_template_name(app, spec),
            "imageName": image_for_spec(spec, python_version=python_version),
            "containerDiskInGb": _container_disk_gb(spec),
            "dockerArgs": "",
            "env": [{"key": k, "value": v} for k, v in template_env.items()],
        },
    }

    if spec.flashboot:
        payload["flashBootType"] = "FLASHBOOT"

    if spec.image_only:
        # a prebuilt worker image runs its own handler, not the runtime
        payload["template"]["dockerArgs"] = spec.docker_args or ""
    elif spec.image:
        # custom images install the runtime before attaching the artifact
        payload["template"]["env"].append(
            {"key": "RUNPOD_RUNTIME_KIND", "value": spec.kind.value}
        )
        payload["template"]["dockerArgs"] = runtime_launcher(spec.kind.value)

    if spec.kind is ResourceKind.API:
        payload["type"] = "LB"
        payload["template"]["ports"] = "80/http"
    if spec.datacenter:
        payload["locations"] = ",".join(spec.datacenter)
    if spec.is_cpu:
        payload["instanceIds"] = spec.cpu
        if not spec.datacenter:
            if any(i.startswith("cpu5") for i in spec.cpu or []):
                payload["locations"] = ",".join(dc.value for dc in CPU5_DATACENTERS)
            else:
                payload["locations"] = ",".join(dc.value for dc in CPU3_DATACENTERS)
    else:
        from .gpu import gpu_ids_value

        payload["gpuIds"] = gpu_ids_value(spec.gpu, pool_members=pool_members)
        payload["gpuCount"] = spec.gpu_count
        payload["minCudaVersion"] = spec.effective_min_cuda_version
        if not spec.datacenter:
            # artifact delivery rides the flash volume (network
            # storage); machines outside storage-cluster regions fail
            # with "requires network storage" and recycle forever
            payload["locations"] = ",".join(dc.value for dc in DEFAULT_DATACENTERS)
    return payload


async def reconcile_endpoints(
    client: AppsApiClient,
    app: App,
    environment: dict[str, Any],
    build_id: str,
    python_version: str,
    *,
    resolver=None,
    activate_build: bool = False,
    environment_created: bool = False,
    events=None,
) -> dict[str, str]:
    """snapshot and reconcile endpoints with best-effort rollback on failure.

    obsolete endpoints are removed after the deployment commits.
    """
    from .volume import VolumeResolver, attach_endpoint_volumes

    for handle in app.resources.values():
        handle.spec.validate()
    if resolver is None:
        resolver = VolumeResolver(client)
        await resolver.preflight([handle.spec for handle in app.resources.values()])
    existing_endpoints = environment.get("endpoints") or []
    existing = {e["name"]: e["id"] for e in existing_endpoints}
    existing_templates = {
        e["name"]: (e.get("template") or {}).get("name") for e in existing_endpoints
    }
    template_token = secrets.token_hex(TEMPLATE_TOKEN_BYTES)
    provisionable = {
        h.spec.name: h
        for h in app.resources.values()
        if h.spec.kind in (ResourceKind.QUEUE, ResourceKind.API)
    }

    from .gpu import needs_gpu_catalog
    from .registry import resolve_registry_auth

    endpoints: dict[str, str] = {}
    snapshots = {}
    undo = []
    activation_attempted = False
    creating = False
    action = "prepare deployment"
    try:
        if provisionable.keys() & existing.keys():
            _phase(events, "snapshot")
        for name in sorted(provisionable.keys() & existing.keys()):
            action = f"read '{name}'"
            snapshots[name] = await client.snapshot_endpoint(existing[name])
            snapshots[name]["flashEnvironmentId"] = environment["id"]
        if activate_build:
            action = "activate the build"
            _phase(events, "activate")
            activation_attempted = True
            await client.deploy_build(environment["id"], build_id)
        _phase(events, "endpoints")
        for name, handle in sorted(provisionable.items()):
            action = f"prepare '{name}'"
            creating = False
            members = None
            if needs_gpu_catalog(handle.spec.gpu):
                members = await client.gpu_pool_members()
            if name in existing:
                template_name = existing_templates.get(name)
            else:
                template_name = _new_template_name(app, handle.spec, template_token)
            payload = _deployed_endpoint_input(
                app,
                handle.spec,
                environment["id"],
                build_id,
                python_version,
                env_name=environment["name"],
                pool_members=members or {},
                template_name=template_name,
            )
            await attach_endpoint_volumes(payload, handle.spec, resolver, app)
            auth_id = await resolve_registry_auth(handle.spec.registry_auth, api=client)
            if auth_id:
                payload["template"]["containerRegistryAuthId"] = auth_id
            if handle.spec.model:
                from .model import model_reference

                payload["modelReferences"] = [model_reference(handle.spec.model)]
            if name in existing:
                payload["id"] = existing[name]
                undo.append((name, existing[name], snapshots[name]))
            action = f"deploy '{name}'"
            creating = name not in existing
            result = await client.save_endpoint(payload)
            endpoints[name] = result["id"]
            if creating:
                undo.append((name, result["id"], None))
            creating = False
            log.info("saved endpoint %s (%s)", name, result["id"])

    except (Exception, asyncio.CancelledError, KeyboardInterrupt) as exc:
        lines = [f"Couldn't {action}: {str(exc) or type(exc).__name__}"]
        if resolver.created_volumes:
            lines.extend(
                [
                    "New storage retained:",
                    *(
                        f"  {volume['kind']} volume '{volume['name']}' ({volume['id']})"
                        for volume in resolver.created_volumes
                    ),
                    "Volumes may contain shared data and still incur charges. "
                    + "Inspect them in the Runpod console and delete only if unused.",
                ]
            )
        rollback_errors = []
        rollback_progress = []
        rollback_action = "start cleanup"
        # The handler unbinds `exc` on exit; the closure reads a stable name.
        failure = exc

        async def rollback():
            nonlocal rollback_action
            rollback_allowed = True
            if activation_attempted:
                rollback_action = "check deployment ownership"
                try:
                    current = await client.get_environment_by_name(
                        app.name, environment["name"]
                    )
                    if not isinstance(current, dict) or "activeBuildId" not in current:
                        raise RuntimeError("activation status unknown")
                    if current["activeBuildId"] != build_id and (
                        undo
                        or current["activeBuildId"] != environment.get("activeBuildId")
                    ):
                        raise RuntimeError("environment changed during deployment")
                except Exception as ownership_exc:
                    rollback_errors.append(
                        f"build: {str(ownership_exc) or type(ownership_exc).__name__}"
                    )
                    rollback_allowed = False
            if rollback_allowed and activation_attempted and not environment_created:
                rollback_action = "restore the previous build"
                try:
                    previous_build = environment.get("activeBuildId")
                    if previous_build:
                        await client.deploy_build(environment["id"], previous_build)
                        rollback_progress.append(f"Restored build {previous_build}.")
                    else:
                        current = await client.get_environment_by_name(
                            app.name, environment["name"]
                        )
                        if (
                            not isinstance(current, dict)
                            or "activeBuildId" not in current
                        ):
                            raise RuntimeError("activation status unknown")
                        if current["activeBuildId"]:
                            raise RuntimeError("no previous build to restore")
                except Exception as restore_exc:
                    rollback_errors.append(
                        f"build: {str(restore_exc) or type(restore_exc).__name__}"
                    )
            if rollback_allowed and creating:
                rollback_action = f"locate '{name}' after an interrupted create"
                try:
                    current = await client.get_environment_by_name(
                        app.name, environment["name"]
                    )
                    if not isinstance(current, dict) or not isinstance(
                        current.get("endpoints"), list
                    ):
                        raise RuntimeError("creation status unknown")
                    matches = [
                        endpoint
                        for endpoint in (current or {}).get("endpoints", [])
                        if (endpoint.get("template") or {}).get("name") == template_name
                        and endpoint["id"] not in existing.values()
                    ]
                    if len(matches) == 1:
                        undo.append((name, matches[0]["id"], None))
                    elif (
                        matches
                        or isinstance(
                            failure,
                            (
                                aiohttp.ClientError,
                                OSError,
                                asyncio.TimeoutError,
                                asyncio.CancelledError,
                                KeyboardInterrupt,
                            ),
                        )
                        or (
                            isinstance(failure, QueryError)
                            and (
                                failure.status_code == 408
                                or (failure.status_code or 0) >= 500
                            )
                        )
                    ):
                        raise RuntimeError("creation status unknown")
                except Exception:
                    rollback_errors.append(f"{name}: creation status unknown")
            for resource, endpoint_id, snapshot in (
                reversed(undo) if rollback_allowed else []
            ):
                rollback_action = (
                    f"{'restore' if snapshot is not None else 'delete'} "
                    f"'{resource}' ({endpoint_id})"
                )
                try:
                    if snapshot is not None:
                        await client.save_endpoint(snapshot)
                    elif not await client.delete_endpoint(endpoint_id):
                        raise RuntimeError("endpoint deletion was not confirmed")
                    rollback_progress.append(
                        f"{'Restored' if snapshot is not None else 'Deleted'} "
                        f"endpoint '{resource}' ({endpoint_id})."
                    )
                except Exception as cleanup_exc:
                    rollback_errors.append(
                        f"{resource} ({endpoint_id}): {str(cleanup_exc) or type(cleanup_exc).__name__}"
                    )
            if environment_created and not rollback_errors:
                rollback_action = f"remove environment {environment['id']}"
                try:
                    current = await client.get_environment_by_name(
                        app.name, environment["name"]
                    )
                    if (
                        not isinstance(current, dict)
                        or "endpoints" not in current
                        or current["endpoints"]
                    ):
                        raise RuntimeError("couldn't confirm the environment is empty")
                    if current.get("activeBuildId") not in (None, build_id):
                        raise RuntimeError("environment changed during deployment")
                    if not await client.delete_environment(environment["id"]):
                        raise RuntimeError("environment deletion was not confirmed")
                except Exception as cleanup_exc:
                    rollback_errors.append(
                        f"environment {environment['id']}: {str(cleanup_exc) or type(cleanup_exc).__name__}"
                    )
            if rollback_errors:
                lines.extend(
                    [
                        "Rollback incomplete:",
                        *(f"  {error}" for error in rollback_errors),
                    ]
                )
                lines.append(
                    f"Check `rp flash env get {shlex.quote(environment['name'])} "
                    f"--app {shlex.quote(app.name)}`. Remaining workers may still incur charges."
                )
            elif undo or activation_attempted:
                lines.append(
                    "Best-effort endpoint and build rollback completed."
                    if resolver.created_volumes
                    else "Best-effort rollback completed."
                )

        cleanup = asyncio.create_task(rollback())
        interrupted = isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt))
        try:
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    interrupted = True
            cleanup.result()
        except BaseException:
            lines.extend(rollback_progress)
            lines.append(f"Rollback interrupted while attempting to {rollback_action}.")
            lines.extend(f"  {error}" for error in rollback_errors)
            lines.append(
                f"Check `rp flash env get {shlex.quote(environment['name'])} "
                f"--app {shlex.quote(app.name)}`. Remaining workers may still incur charges."
            )
            log.warning("\n".join(lines))
            raise
        if interrupted:
            log.warning("\n".join(lines))
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
                raise
            raise asyncio.CancelledError() from exc
        raise EndpointReconciliationError("\n".join(lines)) from exc

    obsolete = existing.keys() - provisionable.keys()
    if obsolete:
        _phase(events, "cleanup")
    for name in sorted(obsolete):
        endpoint_id = existing[name]
        try:
            if not await client.delete_endpoint(endpoint_id):
                raise RuntimeError("endpoint deletion was not confirmed")
        except Exception as exc:
            raise EndpointReconciliationError(
                f"Deployed, but couldn't remove '{name}' ({endpoint_id}): {exc}\n"
                f"Check `rp flash env get {shlex.quote(environment['name'])} "
                f"--app {shlex.quote(app.name)}`."
            ) from exc
        log.info("deleted removed endpoint %s (%s)", name, endpoint_id)

    return endpoints


def _loads_artifact(app: App) -> bool:
    """whether any resource's workers load the project from the artifact."""
    return bool(_artifact_resources(app))


def _phase(events, name: str, detail: str = "") -> None:
    emit(events, "phase", name, detail)


def build_artifact(
    app: App,
    project_root: Path,
    *,
    python_version: str = DEFAULT_PYTHON_VERSION,
    exclude: list[str] | None = None,
    events: object | None = None,
    output: Path | None = None,
) -> Path:
    """vendor, build the manifest, and package one app's artifact."""
    manifest = build_manifest(app, project_root, python_version=python_version)
    _phase(events, "vendor", f"python {python_version}")
    build: BuildResult = build_environment(
        app,
        project_root,
        python_version=python_version,
        exclude=exclude,
        events=events,
    )
    if build.excluded:
        manifest["excludedPackages"] = build.excluded
    _phase(events, "package")
    tar_path = package_project(
        project_root,
        manifest,
        output=output,
        env_dir=build.env_dir,
        include_project=_loads_artifact(app),
    )
    size_mb = tar_path.stat().st_size / (1024 * 1024)
    if size_mb > MAX_ARTIFACT_MB:
        raise BuildError(
            f"artifact is {size_mb:.0f} MB (limit {MAX_ARTIFACT_MB} MB). "
            f"exclude large packages with --exclude (they must then come "
            f"from the worker image) or trim project files via .runpodignore"
        )
    log.info("packaged %s (%.1f MB)", app.name, size_mb)
    return tar_path


async def deploy_app(
    app: App,
    project_root: Path,
    *,
    env_name: str | None = None,
    api: AppsApiClient | None = None,
    python_version: str = DEFAULT_PYTHON_VERSION,
    exclude: list[str] | None = None,
    events: object | None = None,
) -> DeployResult:
    """run the full deploy pipeline for one app."""
    manifest = build_manifest(app, project_root, python_version=python_version)
    client = api or AppsApiClient()
    env_name = env_name or app.env

    # fail fast on unresolvable secret references (workers would boot
    # with the literal template string otherwise)
    from .secret import secret_names, validate_secrets

    referenced = [
        name
        for handle in app.resources.values()
        for name in secret_names(handle.spec.env)
    ]
    await validate_secrets(referenced, api=client)

    from .volume import VolumeResolver

    resolver = VolumeResolver(client, events=events)
    await resolver.preflight([handle.spec for handle in app.resources.values()])
    _phase(events, "vendor", f"python {python_version}")
    build: BuildResult = build_environment(
        app,
        project_root,
        python_version=python_version,
        exclude=exclude,
        events=events,
    )
    if build.excluded:
        manifest["excludedPackages"] = build.excluded
    await _prepare_task_resources(app, manifest, client, events, resolver=resolver)
    _phase(events, "package")
    tar_path = package_project(
        project_root,
        manifest,
        env_dir=build.env_dir,
        include_project=_loads_artifact(app),
    )
    tar_size = tar_path.stat().st_size
    size_mb = tar_size / (1024 * 1024)
    if size_mb > MAX_ARTIFACT_MB:
        raise BuildError(
            f"artifact is {size_mb:.0f} MB (limit {MAX_ARTIFACT_MB} MB). "
            f"exclude large packages with --exclude (they must then come "
            f"from the worker image) or trim project files via .runpodignore"
        )
    log.info("packaged %s (%.1f MB)", app.name, size_mb)

    _phase(events, "upload", f"{size_mb:.1f} MB")
    upload_progress = getattr(events, "upload_progress", None)
    remote_app = await client.get_app_by_name(app.name)
    if remote_app is None:
        remote_app = await client.create_app(app.name)
        log.info("created app %s (%s)", app.name, remote_app["id"])
    app_id = remote_app["id"]

    environments = {e["name"]: e for e in remote_app.get("flashEnvironments") or []}
    environment = environments.get(env_name)
    environment_created = environment is None
    if environment is None:
        environment = await client.create_environment(app_id, env_name)
        log.info("created environment %s (%s)", env_name, environment["id"])

    upload = await client.prepare_artifact_upload(app_id, tar_size)
    await client.upload_tarball(
        upload["uploadUrl"], str(tar_path), progress=upload_progress
    )
    build = await client.finalize_artifact_upload(app_id, upload["objectKey"], manifest)
    definitions = build.get("resourceSpec")
    tasks = {r["name"] for r in manifest["resources"] if r["kind"] == "task"}
    if tasks and (
        not isinstance(definitions, dict)
        or not isinstance(definitions.get("tasks"), dict)
        or set(definitions["tasks"]) != tasks
        or any(
            not isinstance(task, dict) or not task
            for task in definitions["tasks"].values()
        )
    ):
        raise RuntimeError(
            "backend did not acknowledge the registered task definitions"
        )
    log.info("uploaded build %s", build["id"])

    current = await client.get_environment_by_name(app.name, env_name)
    if (
        not isinstance(current, dict)
        or current.get("id") != environment["id"]
        or current.get("name") != env_name
        or "activeBuildId" not in current
        or not isinstance(current.get("endpoints"), list)
    ):
        raise EndpointReconciliationError(
            "Couldn't read the deployment baseline after upload. "
            "The environment is missing, changed, or incomplete."
        )
    environment_created = (
        environment_created
        and not current["activeBuildId"]
        and not current["endpoints"]
    )
    environment = current

    endpoints = await reconcile_endpoints(
        client,
        app,
        environment,
        build["id"],
        python_version,
        resolver=resolver,
        activate_build=True,
        environment_created=environment_created,
        events=events,
    )
    endpoint_ready = getattr(events, "endpoint_ready", None)
    if endpoint_ready is not None:
        for name, endpoint_id in sorted(endpoints.items()):
            endpoint_ready(name, endpoint_id)

    return DeployResult(
        app_name=app.name,
        build_id=build["id"],
        environment_id=environment["id"],
        resources=[r["name"] for r in manifest["resources"]],
        endpoints=endpoints,
    )
