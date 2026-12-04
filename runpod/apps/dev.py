"""dev session: ephemeral live endpoints for `rp flash dev`.

lifecycle: get-or-create endpoints named dev-{app}-{resource} on the
generic worker images (adopting leftovers from a killed session), run
the local entrypoint, and delete every session endpoint on exit. the
api is the only source of truth; nothing is persisted locally.
"""

import asyncio
import logging
import os as _os
import secrets
from typing import Dict, List, Optional, Set, Union

from .api import AppsApiClient
from .app import App
from .errors import AppError
from .gpu import needs_gpu_catalog
from .handles import ApiHandle, FunctionHandle
from .shim import runtime_launcher
from .spec import (
    ResourceKind,
    ResourceSpec,
    normalize_cpu,
    normalize_gpu,
    normalize_workers,
)
from .targets import LiveTarget
from .utils.events import emit
from .utils.names import dev_endpoint_name
from .volume import VolumeResolver

log = logging.getLogger(__name__)


def _comparable(payload: Dict) -> Dict:
    """payload normalized for change detection.

    the generation env is bumped on every refresh by design; strip it so
    only real configuration differences count.
    """
    import copy

    clean = copy.deepcopy(payload)
    clean.pop("id", None)
    template = clean.get("template") or {}
    template["env"] = [
        e for e in template.get("env") or [] if e.get("key") != GENERATION_ENV
    ]
    return clean


def _changed_fields(old: Dict, new: Dict) -> List[str]:
    """human-readable names of top-level payload fields that differ."""
    fields = []
    for key in sorted(set(old) | set(new)):
        if old.get(key) == new.get(key):
            continue
        if key == "template":
            t_old, t_new = old.get(key) or {}, new.get(key) or {}
            for sub in sorted(set(t_old) | set(t_new)):
                if t_old.get(sub) != t_new.get(sub):
                    fields.append("image" if sub == "imageName" else sub)
        else:
            fields.append(key)
    return fields


def _image_for(spec: ResourceSpec) -> str:
    """dev worker image: custom image, env override, or the builtin
    runtime image matched to the local python (dev requests carry
    pickled source, so client and worker versions should align)."""

    if spec.image:
        return spec.image

    override = _os.getenv("RUNPOD_DEV_IMAGE")
    if override:
        return override

    from .images import image_for_spec, local_python_version

    return image_for_spec(spec, python_version=local_python_version())


def _render_env(env):
    from .secret import render_env

    return render_env(env)


def _client_api_key() -> str:
    from .utils.network import api_key

    try:
        return api_key()
    except RuntimeError:
        # payload construction must not require credentials (tests,
        # dry runs); the session itself fails loudly on its first call
        return ""


def _cpu_locations(instance_ids: List[str]) -> str:
    """locations covering every requested cpu flavor's stock, limited to
    datacenters with storage and S3 support. the flash images are
    autocached on every host (host imagecache daemon, no DC filter), so
    the widest supported spread maximizes provisioning odds."""
    from .datacenter import CPU3_DATACENTERS, CPU5_DATACENTERS

    if any(i.startswith("cpu5") for i in instance_ids):
        return ",".join(dc.value for dc in CPU5_DATACENTERS)
    return ",".join(dc.value for dc in CPU3_DATACENTERS)


# template env var bumped on refresh; env is a version-triggering template
# property, so changing it recreates all workers server-side
GENERATION_ENV = "RUNPOD_DEV_GENERATION"


def _endpoint_input(
    app: App,
    spec: ResourceSpec,
    generation: int = 1,
    *,
    pool_members: Optional[Dict[str, Set[str]]] = None,
    template_name: Optional[str] = None,
) -> Dict:
    """build a live endpoint payload with an atomically bound container config.

    template_name names the bound template; without it the api client
    falls back to the endpoint name.
    """

    spec.validate()
    workers = normalize_workers(spec.workers)
    resource_env = _render_env(spec.env)
    resource_env["RUNPOD_DEV_RESOURCE"] = spec.name
    if spec.kind is ResourceKind.API:
        resource_env["PORT"] = "80"
        resource_env["PORT_HEALTH"] = "80"

    payload: Dict = {
        "name": dev_endpoint_name(app.name, spec.name),
        "workersMin": workers[0],
        "workersMax": workers[1],
        "idleTimeout": spec.idle_timeout,
        "scalerType": spec.effective_scaler_type,
        "scalerValue": spec.scaler_value,
        "executionTimeoutMs": spec.execution_timeout_ms,
        "template": {
            "imageName": _image_for(spec),
            "containerDiskInGb": spec.container_disk_gb or (10 if spec.is_cpu else 30),
            "dockerArgs": "",
            "env": [
                {"key": GENERATION_ENV, "value": str(generation)},
                # nested .remote() calls from inside a dev worker need
                # credentials and the dev-session marker to resolve
                # sibling dev endpoints by name
                *(
                    [{"key": "RUNPOD_API_KEY", "value": key}]
                    if (key := _client_api_key())
                    else []
                ),
                {"key": "RUNPOD_DEV_APP", "value": app.name},
                *(
                    [
                        {
                            "key": "RUNPOD_MAX_CONCURRENCY",
                            "value": str(spec.max_concurrency),
                        }
                    ]
                    if spec.max_concurrency > 1
                    else []
                ),
                *({"key": k, "value": v} for k, v in resource_env.items()),
            ],
        },
    }

    if template_name:
        payload["template"]["name"] = template_name
    if spec.flashboot:
        payload["flashBootType"] = "FLASHBOOT"

    if spec.image:
        # custom images install and start the independently released runtime
        payload["template"]["env"].append(
            {"key": "RUNPOD_RUNTIME_KIND", "value": spec.kind.value}
        )
        for key in ("RUNPOD_RUNTIME_PACKAGE_SPEC", "RUNPOD_PACKAGE_SPEC"):
            if value := _os.environ.get(key):
                payload["template"]["env"].append({"key": key, "value": value})
        payload["template"]["dockerArgs"] = runtime_launcher(spec.kind.value)
    if spec.kind is ResourceKind.API:
        payload["type"] = "LB"
        payload["template"]["ports"] = "80/http"
    if spec.datacenter:
        payload["locations"] = ",".join(spec.datacenter)
    if spec.is_cpu:
        payload["instanceIds"] = spec.cpu
        if not spec.datacenter:
            payload["locations"] = _cpu_locations(normalize_cpu(spec.cpu) or [])
    else:
        from .gpu import gpu_ids_value

        payload["gpuIds"] = gpu_ids_value(
            normalize_gpu(spec.gpu), pool_members=pool_members
        )
        payload["gpuCount"] = spec.gpu_count
        payload["minCudaVersion"] = spec.effective_min_cuda_version
    return payload


class DevSession:
    """owns the live endpoints for one `rp flash dev` invocation.

    lifecycle: adopt-or-create by name on start, reconcile on refresh
    (config updates + a generation bump that recreates workers so every
    request after a code change runs fully fresh), delete on stop.

    `events`, when provided, receives lifecycle callbacks:
    provisioning(name, kind, hardware), adopted(name, id),
    ready(name, id), refreshed(name, generation), deleted(name).
    """

    def __init__(
        self,
        apps: List[App],
        api: Optional[AppsApiClient] = None,
        events: Optional[object] = None,
    ):
        self.apps = apps
        self.api = api or AppsApiClient()
        self.generation = 1
        self.events = events
        # endpoint name -> id for everything this session owns
        self._endpoints: Dict[str, str] = {}
        self._resource_names: Dict[str, str] = {}
        # endpoint name -> comparable payload, for refresh diffing
        self._payloads: Dict[str, Dict] = {}
        # volumes resolve once per session (placement is stable)
        self._volume_resolver: Optional["VolumeResolver"] = None
        # template names are unique per owner, and a deleted endpoint keeps
        # its template for a while, so a fixed name collides when the same
        # app starts again soon after. endpoint names stay fixed for adoption.
        self._template_token = secrets.token_hex(3)

    def _template_name(self, endpoint_name: str) -> str:
        """this session's name for an endpoint's bound template."""
        return f"{endpoint_name}-{self._template_token}"

    def _emit(self, event: str, *args) -> None:
        emit(self.events, event, *args)

    async def _attach_volumes(self, payload: Dict, spec, app) -> None:
        """resolve the resource's volumes and registry auth onto a
        dev endpoint payload."""
        from .registry import resolve_registry_auth
        from .volume import VolumeResolver, attach_endpoint_volumes

        if spec.registry_auth:
            auth_id = await resolve_registry_auth(spec.registry_auth, api=self.api)
            payload["template"]["containerRegistryAuthId"] = auth_id
        if spec.model:
            from .model import model_reference

            payload["modelReferences"] = [model_reference(spec.model)]
        if self._volume_resolver is None:
            self._volume_resolver = VolumeResolver(self.api, events=self.events)
        await attach_endpoint_volumes(payload, spec, self._volume_resolver, app)

    @property
    def _endpoint_ids(self) -> List[str]:
        return list(self._endpoints.values())

    def _provisionable(self, app: App) -> List[Union[FunctionHandle, ApiHandle]]:
        """endpoints only; tasks have no standing infra to manage."""
        return [
            h
            for h in app.resources.values()
            if h.spec.kind in (ResourceKind.QUEUE, ResourceKind.API)
        ]

    async def start(self) -> None:
        """provision (or adopt) a live endpoint per queue/api resource and
        register the targets on each app."""
        self._emit("session_starting")
        from .secret import secret_names, validate_secrets

        referenced = [
            name
            for app in self.apps
            for handle in app.resources.values()
            for name in secret_names(handle.spec.env)
        ]
        await validate_secrets(referenced, api=self.api)
        from .volume import VolumeResolver

        self._volume_resolver = VolumeResolver(self.api, events=self.events)
        await self._volume_resolver.preflight(
            [handle.spec for app in self.apps for handle in app.resources.values()]
        )
        for app in self.apps:
            # task targets read the sink off the app at resolve time
            app._dev_events = self.events
        existing = {e["name"]: e for e in await self.api.list_my_endpoints()}

        for app in self.apps:
            for handle in self._provisionable(app):
                spec = handle.spec
                name = dev_endpoint_name(app.name, spec.name)
                found = existing.get(name)
                if found:
                    self._endpoints[name] = found["id"]
                    self._resource_names[name] = spec.name
                spec.validate()
                members = None
                if needs_gpu_catalog(normalize_gpu(spec.gpu)):
                    members = await self.api.gpu_pool_members()
                payload = _endpoint_input(
                    app,
                    spec,
                    self.generation,
                    pool_members=members or {},
                    template_name=self._template_name(name),
                )
                await self._attach_volumes(payload, spec, app)

                hardware = ",".join(
                    normalize_cpu(spec.cpu) or normalize_gpu(spec.gpu) or ["any"]
                )
                if found:
                    # adopt: reconcile the leftover endpoint to the
                    # current spec instead of creating a duplicate
                    self._emit("adopted", spec.name, found["id"])
                    payload["id"] = found["id"]
                    result = await self.api.save_endpoint(payload)
                    endpoint_id = result["id"]
                    log.info("adopted dev endpoint %s (%s)", name, endpoint_id)
                else:
                    self._emit("provisioning", spec.name, spec.kind.value, hardware)
                    result = await self._create_tracked(name, spec.name, payload)
                    endpoint_id = result["id"]
                    log.info("provisioned dev endpoint %s (%s)", name, endpoint_id)

                self._endpoints[name] = endpoint_id
                self._resource_names[name] = spec.name
                self._emit("ready", spec.name, endpoint_id)
                self._payloads[name] = _comparable(payload)
                app._dev_targets[spec.name] = LiveTarget(
                    endpoint_id,
                    spec.name,
                    events=self.events,
                    api=self.api,
                )

        self._emit("session_started")

    async def refresh(self, apps: List[App]) -> None:
        """reconcile endpoints against a re-scanned set of apps.

        every surviving endpoint gets the new config plus a bumped
        generation env var; env is a version-triggering template
        property, so the platform recreates all workers and subsequent
        requests execute in fresh processes. added resources are
        provisioned, removed ones deleted."""

        from .volume import VolumeResolver

        if self._volume_resolver is None:
            self._volume_resolver = VolumeResolver(self.api, events=self.events)
        await self._volume_resolver.preflight(
            [handle.spec for app in apps for handle in app.resources.values()]
        )
        self.generation += 1
        self.apps = apps
        for app in apps:
            # re-scanned apps are fresh instances; re-attach the sink
            # so task lifecycle events keep rendering after reloads
            app._dev_events = self.events

        desired: Dict[str, tuple] = {}
        for app in apps:
            for handle in self._provisionable(app):
                name = dev_endpoint_name(app.name, handle.spec.name)
                desired[name] = (app, handle)

        # delete endpoints whose resources disappeared
        failures = []
        for name in list(self._endpoints):
            if name not in desired:
                endpoint_id = self._endpoints[name]
                resource = self._resource_names[name]
                try:
                    await self.api.delete_endpoint(endpoint_id)
                except Exception as exc:
                    failures.append(f"{resource} ({endpoint_id}): {exc}")
                    self._emit("delete_failed", resource)
                    log.warning("failed to delete %s (%s): %s", name, endpoint_id, exc)
                else:
                    del self._endpoints[name]
                    del self._resource_names[name]
                    self._payloads.pop(name, None)
                    self._emit("resource_removed", resource)
                    log.info("deleted removed dev endpoint %s", name)

        if failures:
            raise AppError("dev cleanup incomplete: " + "; ".join(failures))

        # update survivors (config + generation bump) and create additions
        for name, (app, handle) in desired.items():
            handle.spec.validate()
            members = None
            if needs_gpu_catalog(handle.spec.gpu):
                members = await self.api.gpu_pool_members()
            payload = _endpoint_input(
                app,
                handle.spec,
                self.generation,
                pool_members=members or {},
                template_name=self._template_name(name),
            )
            await self._attach_volumes(payload, handle.spec, app)

            existing_id = self._endpoints.get(name)
            comparable = _comparable(payload)
            previous = self._payloads.get(name)

            if existing_id:
                payload["id"] = existing_id
                result = await self.api.save_endpoint(payload)
            else:
                result = await self._create_tracked(name, handle.spec.name, payload)
            endpoint_id = result["id"]

            self._endpoints[name] = endpoint_id
            self._resource_names[name] = handle.spec.name
            self._payloads[name] = comparable
            app._dev_targets[handle.spec.name] = LiveTarget(
                endpoint_id,
                handle.spec.name,
                events=self.events,
                api=self.api,
            )

            spec = handle.spec
            hardware = ",".join(
                normalize_cpu(spec.cpu) or normalize_gpu(spec.gpu) or ["any"]
            )

            if previous is None:
                self._emit("resource_added", spec.name, spec.kind.value, hardware)
            elif previous != comparable:
                self._emit(
                    "resource_changed",
                    spec.name,
                    _changed_fields(previous, comparable),
                )

            log.info(
                "refreshed dev endpoint %s (%s, generation %d)",
                name,
                endpoint_id,
                self.generation,
            )

    async def _create_tracked(self, name: str, resource: str, payload: Dict) -> Dict:
        """create an endpoint, recording it even if the session is
        cancelled mid-request, so teardown deletes it."""
        create = asyncio.ensure_future(self.api.save_endpoint(payload))
        try:
            return await asyncio.shield(create)
        except asyncio.CancelledError:
            await self._record_late_create(create, name, resource)
            raise

    async def _record_late_create(
        self, create: "asyncio.Future[Dict]", name: str, resource: str
    ) -> None:
        """wait for a create the session was cancelled during, and record
        the endpoint it made."""
        try:
            result = await create
        except Exception:  # noqa: BLE001 - the create failed; nothing to track
            return
        self._endpoints[name] = result["id"]
        self._resource_names[name] = resource

    async def stop(self, events: Optional[object] = None) -> None:
        """delete every endpoint this session owns.

        events, when given, overrides the session sink for teardown
        rendering: cleanup_started(total), deleting(name), deleted(name),
        delete_failed(name).
        """
        sink = events if events is not None else self.events

        pending = list(self._endpoints.items())
        failures = []
        emit(sink, "cleanup_started", len(pending))
        for name, endpoint_id in pending:
            resource = self._resource_names[name]
            emit(sink, "deleting", resource)
            try:
                await self.api.delete_endpoint(endpoint_id)
            except Exception as exc:
                failures.append(f"{resource} ({endpoint_id}): {exc}")
                emit(sink, "delete_failed", resource)
                log.warning("failed to delete dev endpoint %s: %s", endpoint_id, exc)
            else:
                del self._endpoints[name]
                del self._resource_names[name]
                self._payloads.pop(name, None)
                emit(sink, "deleted", resource)
                log.info("deleted dev endpoint %s (%s)", name, endpoint_id)
        for app in self.apps:
            app._dev_targets.clear()
            app._dev_events = None
        if failures:
            raise AppError("dev cleanup incomplete: " + "; ".join(failures))

    async def __aenter__(self) -> "DevSession":
        try:
            await self.start()
        except BaseException:
            await self.stop()
            raise
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.stop()
