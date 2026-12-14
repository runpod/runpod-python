"""queue stubs with image=: an app runs a prebuilt worker image.

Queue(app=<App>, name=..., image=...) declares a queue endpoint on that
app without a decorated function. the image's own start command (or the
one given in args) runs; jobs carry plain input the image's handler reads.
without image= a Queue stays a client for a resource deployed elsewhere.
"""

import ast
import tarfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import runpod.apps.stubs as stubs_module
from runpod.apps import App, Queue
from runpod.apps.app import _clear_registry
from runpod.apps.build import BuildResult, build_environment
from runpod.apps.deploy import (
    _deployed_endpoint_input,
    build_artifact,
    build_manifest,
    deploy_app,
)
from runpod.apps.dev import DevSession, _endpoint_input
from runpod.apps.discovery_state import DISCOVERY_ENV, DiscoveryInvocationError
from runpod.apps.errors import InvalidResourceError
from runpod.apps.spec import ResourceKind, ResourceSpec
from runpod.apps.targets import (
    EMPTY_INPUT_PLACEHOLDER,
    LiveTarget,
    SentinelTarget,
    empty_input,
)
from runpod.apps.utils.names import dev_endpoint_name

IMAGE = "runpod/mock-worker:latest"
START_COMMAND = "python3 -u /handler.py --generator"


@pytest.fixture(autouse=True)
def clean_registry():
    _clear_registry()
    yield
    _clear_registry()


def _env(payload):
    return {e["key"]: e["value"] for e in payload["template"]["env"]}


class FakeTarget:
    """records submitted payloads and answers like a completed queue job."""

    def __init__(self, output=None):
        self.payloads = []
        self.status_requests = []
        self.output = output if output is not None else {"ok": True}

    async def invoke(self, payload, *, timeout=None):
        self.payloads.append(payload)
        return self.output

    async def submit(self, payload):
        self.payloads.append(payload)
        return {"id": "job-1", "status": "IN_QUEUE"}

    async def stream_job(self, job_id):
        yield {"job": job_id}

    async def job_status(self, job_id):
        self.status_requests.append(job_id)
        return {"id": job_id, "status": "COMPLETED"}


class TestRegistration:
    def test_registers_queue_resource_for_the_image(self):
        app = App("e2e")

        worker = Queue(app=app, name="mock", image=IMAGE, gpu="ADA_24")

        assert app.resources["mock"] is worker
        assert worker.spec.kind is ResourceKind.QUEUE
        assert worker.spec.image == IMAGE
        assert worker.spec.image_only is True
        assert worker.spec.docker_args is None

    def test_keeps_start_command(self):
        app = App("e2e")

        worker = Queue(app=app, name="mock", image=IMAGE, args=START_COMMAND)

        assert worker.spec.docker_args == START_COMMAND

    def test_rejects_a_non_string_start_command(self):
        app = App("e2e")

        with pytest.raises(InvalidResourceError, match="args must be a string"):
            Queue(app=app, name="mock", image=IMAGE, args=42)

        assert "mock" not in app.resources

    def test_passes_scaling_settings_through(self):
        app = App("e2e")

        worker = Queue(
            app=app, name="mock", image=IMAGE, workers=(0, 3), idle_timeout=5
        )

        assert worker.spec.workers == (0, 3)
        assert worker.spec.idle_timeout == 5

    def test_rejects_concurrency_the_image_cannot_see(self):
        # a stock worker image reads concurrency from its own handler config,
        # so a value here would be silently ignored
        app = App("e2e")

        with pytest.raises(InvalidResourceError, match="max_concurrency"):
            Queue(app=app, name="mock", image=IMAGE, max_concurrency=4)

        assert "mock" not in app.resources

    def test_accepts_the_default_concurrency(self):
        app = App("e2e")

        worker = Queue(app=app, name="mock", image=IMAGE, max_concurrency=1)

        assert worker.spec.max_concurrency == 1

    def test_takes_the_environment_from_the_app(self):
        app = App("e2e", env="staging")

        worker = Queue(app=app, name="mock", image=IMAGE)

        assert worker.app_name == "e2e"
        assert worker.env == "staging"

    def test_env_sets_container_variables(self):
        app = App("e2e")

        worker = Queue(app=app, name="mock", image=IMAGE, env={"MODE": "fast"})

        assert worker.spec.env == {"MODE": "fast"}

    def test_rejects_an_environment_name(self):
        app = App("e2e")

        with pytest.raises(InvalidResourceError, match="App"):
            Queue(app=app, name="mock", image=IMAGE, env="staging")

    @pytest.mark.parametrize("image", ["", "   "])
    def test_requires_a_non_empty_image(self, image):
        app = App("e2e")

        with pytest.raises(InvalidResourceError, match="image"):
            Queue(app=app, name="mock", image=image)

    def test_image_needs_an_app_object(self):
        with pytest.raises(InvalidResourceError, match="App"):
            Queue(app="e2e", name="mock", image=IMAGE)

    def test_image_needs_a_name(self):
        app = App("e2e")

        with pytest.raises(InvalidResourceError, match="name"):
            Queue(app=app, id="ep-1", image=IMAGE)

    def test_resource_settings_need_an_image(self):
        with pytest.raises(InvalidResourceError, match="image="):
            Queue(app="other-app", name="mock", gpu="ADA_24")

    def test_app_object_needs_an_image(self):
        app = App("e2e")

        with pytest.raises(InvalidResourceError, match="image="):
            Queue(app=app, name="mock")

    def test_duplicate_name_is_rejected(self):
        app = App("e2e")
        Queue(app=app, name="mock", image=IMAGE)

        with pytest.raises(InvalidResourceError, match="duplicate"):
            Queue(app=app, name="mock", image=IMAGE)

    def test_start_command_needs_an_image_only_resource(self):
        with pytest.raises(InvalidResourceError, match="args"):
            ResourceSpec(
                kind=ResourceKind.QUEUE, name="mock", image=IMAGE, docker_args="x"
            )

    def test_image_only_resources_are_queues(self):
        with pytest.raises(InvalidResourceError, match="queue"):
            ResourceSpec(
                kind=ResourceKind.API, name="mock", image=IMAGE, image_only=True
            )


class TestPlainStub:
    """without image= a Queue still reaches a resource deployed elsewhere."""

    def test_is_not_registered_anywhere(self):
        app = App("e2e")

        Queue(app="e2e", name="mock")

        assert app.resources == {}

    def test_resolves_through_the_sentinel(self):
        stub = Queue(app="other-app", name="transcribe", env="prod")

        target = stub._target()

        assert isinstance(target, SentinelTarget)

    def test_has_no_resource_spec(self):
        assert not hasattr(Queue(app="other-app", name="transcribe"), "spec")


class TestDeployPayload:
    def test_runs_the_start_command_instead_of_the_runtime(self):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE, args=START_COMMAND)

        payload = _deployed_endpoint_input(app, worker.spec, "env-1", "b-1", "3.12")

        assert payload["template"]["imageName"] == IMAGE
        assert payload["template"]["dockerArgs"] == START_COMMAND
        assert "RUNPOD_RUNTIME_KIND" not in _env(payload)

    def test_without_args_keeps_the_image_command(self):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)

        payload = _deployed_endpoint_input(app, worker.spec, "env-1", "b-1", "3.12")

        assert payload["template"]["dockerArgs"] == ""

    def test_carries_user_env(self):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE, env={"MODE": "fast"})

        payload = _deployed_endpoint_input(app, worker.spec, "env-1", "b-1", "3.12")

        assert _env(payload)["MODE"] == "fast"

    def test_mixed_app_keeps_runtime_specs_from_the_image(self, monkeypatch):
        # a package spec can be a credentialed private url meant for the
        # app's own resources; a third-party image must never see it
        runtime_keys = (
            "RUNPOD_RUNTIME_TAG",
            "RUNPOD_RUNTIME_PACKAGE_SPEC",
            "RUNPOD_PACKAGE_SPEC",
        )
        for key in runtime_keys:
            monkeypatch.setenv(key, f"https://user:token@example.com/{key}")
        app = App("e2e")

        @app.queue(name="prep", cpu="cpu3c-1-2", image="my/image:1")
        def prep():
            pass

        worker = Queue(app=app, name="mock", image=IMAGE)

        prep_env = _env(
            _deployed_endpoint_input(app, prep.spec, "env-1", "b-1", "3.12")
        )
        image_env = _env(
            _deployed_endpoint_input(app, worker.spec, "env-1", "b-1", "3.12")
        )

        assert all(key in prep_env for key in runtime_keys)
        assert not any(key in image_env for key in runtime_keys)

    def test_manifest_marks_the_resource_image_only(self, tmp_path: Path):
        app = App("e2e")
        Queue(app=app, name="mock", image=IMAGE, args=START_COMMAND)

        manifest = build_manifest(app, tmp_path)

        (entry,) = manifest["resources"]
        assert entry["imageOnly"] is True
        assert "module" not in entry


class TestDevPayload:
    def test_runs_the_start_command_instead_of_the_runtime(self):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE, args=START_COMMAND)

        payload = _endpoint_input(app, worker.spec)

        assert payload["template"]["imageName"] == IMAGE
        assert payload["template"]["dockerArgs"] == START_COMMAND
        assert "RUNPOD_RUNTIME_KIND" not in _env(payload)

    def test_does_not_hand_the_account_key_to_the_image(self, monkeypatch):
        monkeypatch.setenv("RUNPOD_API_KEY", "secret-key")
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)

        payload = _endpoint_input(app, worker.spec)

        assert "RUNPOD_API_KEY" not in _env(payload)

    async def test_session_registers_a_raw_target(self):
        app = App("e2e")
        Queue(app=app, name="mock", image=IMAGE)
        api = AsyncMock()
        api.list_my_endpoints.return_value = []
        api.save_endpoint.return_value = {"id": "ep-new"}

        await DevSession([app], api=api).start()

        target = app._dev_targets["mock"]
        assert target.endpoint_id == "ep-new"
        assert target.raw is True

    async def test_refresh_registers_a_raw_target(self):
        app = App("e2e")
        Queue(app=app, name="mock", image=IMAGE)
        api = AsyncMock()
        api.list_my_endpoints.return_value = []
        api.save_endpoint.return_value = {"id": "ep-new"}
        session = DevSession([app], api=api)
        await session.start()
        started = app._dev_targets["mock"]

        await session.refresh([app])

        target = app._dev_targets["mock"]
        assert target is not started
        assert target.raw is True


class TestRawLiveTarget:
    def test_returns_worker_output_unchanged(self):
        target = LiveTarget("ep-1", "mock", raw=True)
        output = {"success": True, "value": 3}

        assert target.unwrap({"status": "COMPLETED", "output": output}) == output

    def test_keeps_a_single_item_list(self):
        target = LiveTarget("ep-1", "mock", raw=True)
        output = [{"value": 3}]

        assert target.unwrap({"status": "COMPLETED", "output": output}) == output

    async def test_streams_worker_chunks_unchanged(self):
        target = LiveTarget("ep-1", "mock", raw=True)
        chunks = [{"success": True, "value": 3}, {"value": 4}]

        async def stream(job_id, *, timeout):
            for chunk in chunks:
                yield chunk

        target._client.stream = stream

        assert [c async for c in target.stream_job("job-1", timeout=5)] == chunks


class TestDevSibling:
    """a decorated dev worker reaches an image queue sibling by name."""

    async def _sibling_target(self, monkeypatch, app, spec):
        api = AsyncMock()
        api.list_my_endpoints.return_value = [
            {"id": "ep-sib", "name": dev_endpoint_name(app.name, spec.name)}
        ]
        monkeypatch.setattr("runpod.apps.api.AppsApiClient", lambda: api)
        return await app._resolve_dev_sibling(spec)

    async def test_image_sibling_is_raw(self, monkeypatch):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)

        target = await self._sibling_target(monkeypatch, app, worker.spec)

        assert target.endpoint_id == "ep-sib"
        assert target.raw is True

    async def test_function_sibling_decodes_envelopes(self, monkeypatch):
        app = App("e2e")

        @app.queue(name="fn", cpu="cpu3c-1-2")
        def fn():
            pass

        target = await self._sibling_target(monkeypatch, app, fn.spec)

        assert target.raw is False


class TestInvocation:
    async def test_remote_sends_plain_input(self, monkeypatch):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)
        target = FakeTarget(output={"echo": "hi"})
        monkeypatch.setattr(app, "_resolve", AsyncMock(return_value=target))

        result = await worker.remote.aio(prompt="hi")

        assert result == {"echo": "hi"}
        assert target.payloads == [{"input": {"prompt": "hi"}}]

    async def test_spawn_returns_a_job(self, monkeypatch):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)
        target = FakeTarget()
        monkeypatch.setattr(app, "_resolve", AsyncMock(return_value=target))

        job = await worker.spawn.aio(prompt="hi")

        assert job.id == "job-1"
        assert target.payloads == [{"input": {"prompt": "hi"}}]

    async def test_options_ride_with_the_job(self, monkeypatch):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)
        target = FakeTarget()
        monkeypatch.setattr(app, "_resolve", AsyncMock(return_value=target))

        await worker.with_options(execution_timeout=30).remote.aio(prompt="hi")

        assert target.payloads == [
            {"input": {"prompt": "hi"}, "policy": {"executionTimeout": 30}}
        ]

    async def test_remote_without_arguments_sends_empty_input(self, monkeypatch):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)
        target = FakeTarget()
        monkeypatch.setattr(app, "_resolve", AsyncMock(return_value=target))

        await worker.remote.aio()

        assert target.payloads == [{"input": {}}]

    async def test_spawn_without_arguments_sends_empty_input(self, monkeypatch):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)
        target = FakeTarget()
        monkeypatch.setattr(app, "_resolve", AsyncMock(return_value=target))

        job = await worker.spawn.aio()

        assert job.id == "job-1"
        assert target.payloads == [{"input": {}}]

    async def test_stream_without_arguments_sends_empty_input(self, monkeypatch):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)
        target = FakeTarget()
        monkeypatch.setattr(app, "_resolve", AsyncMock(return_value=target))

        chunks = [chunk async for chunk in worker.stream.aio()]

        assert chunks == [{"job": "job-1"}]
        assert target.payloads == [{"input": {}}]

    def test_empty_input_is_a_fresh_dict_per_call(self):
        first = empty_input()
        first["mutated"] = True

        assert empty_input() == dict(EMPTY_INPUT_PLACEHOLDER)

    async def test_plain_stub_placeholder_is_a_fresh_dict_per_call(self):
        stub = Queue(app="other-app", name="q")

        with patch.object(SentinelTarget, "invoke", new_callable=AsyncMock) as invoke:
            await stub.remote.aio()
            invoke.await_args_list[0].args[0]["input"]["mutated"] = True
            await stub.remote.aio()

        assert invoke.await_args_list[1].args[0] == {
            "input": dict(EMPTY_INPUT_PLACEHOLDER)
        }

    async def test_plain_stub_without_arguments_keeps_the_placeholder(self):
        stub = Queue(app="other-app", name="q")

        with patch.object(SentinelTarget, "invoke", new_callable=AsyncMock) as invoke:
            await stub.remote.aio()

        invoke.assert_awaited_once_with({"input": dict(EMPTY_INPUT_PLACEHOLDER)})

    def test_options_do_not_register_another_resource(self):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)

        clone = worker.with_options(execution_timeout=30)

        assert app.resources == {"mock": worker}
        assert clone.spec is worker.spec

    async def test_resolves_through_the_app(self, monkeypatch):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)
        resolve = AsyncMock(return_value=FakeTarget())
        monkeypatch.setattr(app, "_resolve", resolve)

        await worker.remote.aio(prompt="hi")

        resolve.assert_awaited_once_with(worker.spec)

    async def test_job_resolves_through_the_app(self, monkeypatch):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)
        target = FakeTarget()
        resolve = AsyncMock(return_value=target)
        monkeypatch.setattr(app, "_resolve", resolve)

        job = await worker.job.aio("job-1")
        status = await job.status.aio()

        resolve.assert_awaited_once_with(worker.spec)
        assert status == "COMPLETED"
        assert target.status_requests == ["job-1"]

    async def test_refuses_calls_during_a_discovery_scan(self, monkeypatch):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)
        monkeypatch.setenv(DISCOVERY_ENV, "scan")

        with pytest.raises(DiscoveryInvocationError):
            await worker.remote.aio(prompt="hi")

    def test_remote_blocks_for_the_result_outside_async(self, monkeypatch):
        app = App("e2e")
        worker = Queue(app=app, name="mock", image=IMAGE)
        target = FakeTarget(output="hello")
        monkeypatch.setattr(app, "_resolve", AsyncMock(return_value=target))

        assert worker.remote(mock_return="hello") == "hello"


APPS_PACKAGE = "runpod.apps"
APP_MODULE = f"{APPS_PACKAGE}.app"
# the package re-exports App from app, so importing it runs app as well
APP_IMPORT_NAMES = frozenset({APP_MODULE, f"{APPS_PACKAGE}.App"})


def _runtime_imported_modules(source: str, package: str = APPS_PACKAGE) -> set[str]:
    """absolute names a module may import at runtime, skipping TYPE_CHECKING.

    source is read as a module of package, so relative imports resolve
    against it. `from X import name` yields both X and X.name, because name
    can be a submodule (`from . import app` imports runpod.apps.app).
    """
    type_only: set[int] = set()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and ast.unparse(node.test) in {
            "TYPE_CHECKING",
            "typing.TYPE_CHECKING",
        }:
            for child in node.body:
                type_only.update(id(n) for n in ast.walk(child))

    modules: set[str] = set()
    for node in ast.walk(tree):
        if id(node) in type_only:
            continue
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = package.rsplit(".", node.level - 1)[0]
                base = f"{parent}.{base}" if base else parent
            modules.add(base)
            modules.update(f"{base}.{alias.name}" for alias in node.names)
    return modules


def _imports_app_at_runtime(source: str) -> bool:
    return not APP_IMPORT_NAMES.isdisjoint(_runtime_imported_modules(source))


class TestImports:
    def test_stubs_import_nothing_from_app_at_runtime(self):
        # app imports stubs to register image queues, so a runtime import
        # of app from stubs is cyclic. type-only imports never execute
        source = Path(stubs_module.__file__).read_text()

        assert not _imports_app_at_runtime(source)

    @pytest.mark.parametrize(
        "statement",
        [
            "from .app import App",
            "from . import app",
            "from . import spec, app as app_module",
            "import runpod.apps.app",
            "import runpod.apps.app as app_module",
            "from runpod.apps import app",
            "from runpod.apps.app import App",
            "from runpod.apps import App",
            "from runpod.apps import App as DeclaringApp",
            "from . import App",
        ],
    )
    def test_every_runtime_form_of_an_app_import_is_found(self, statement):
        assert _imports_app_at_runtime(statement + "\n")

    @pytest.mark.parametrize(
        "statement",
        [
            "from .spec import ResourceSpec",
            "from . import spec",
            "import runpod.apps.spec",
            "from runpod.apps import spec",
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from . import app\n",
        ],
    )
    def test_imports_of_other_modules_are_not_app_imports(self, statement):
        assert not _imports_app_at_runtime(statement + "\n")


class TestBuild:
    def test_image_only_app_vendors_nothing(self, tmp_path):
        # image queues never load the artifact, so project dependencies,
        # even ones the artifact would reject, play no part in the build
        (tmp_path / "requirements.txt").write_text("runpod>=2.4.1\n")
        app = App("e2e")
        Queue(app=app, name="mock", image=IMAGE)

        with patch("runpod.apps.build.vendor") as vendor:
            result = build_environment(app, tmp_path, scratch_dir=tmp_path / "s")

        vendor.assert_not_called()
        assert result.requirements == []
        assert result.excluded == []
        assert result.env_dir.is_dir()


MANIFEST_MEMBER = "runpod_manifest.json"
CREDENTIALED_REQUIREMENT = "private-pkg @ https://user:token@pypi.example.com/p.whl\n"
CREDENTIAL = "sk-live-not-a-real-key"
CREDENTIALED_ARGS = f"python /handler.py --api-key {CREDENTIAL}"


def _write_private_project(root: Path) -> None:
    """project files a third-party worker image must never receive."""
    (root / "proprietary.py").write_text("SECRET_ALGORITHM = 1\n")
    (root / "requirements.txt").write_text(CREDENTIALED_REQUIREMENT)


def _artifact_members(path) -> list[str]:
    with tarfile.open(path) as tar:
        return sorted(tar.getnames())


def _deploy_api() -> AsyncMock:
    api = AsyncMock()
    api.get_app_by_name.return_value = None
    api.create_app.return_value = {"id": "app-1", "flashEnvironments": []}
    api.create_environment.return_value = {"id": "env-1", "name": "default"}
    api.get_environment_by_name.return_value = {
        "id": "env-1",
        "name": "default",
        "activeBuildId": None,
        "endpoints": [],
    }
    api.prepare_artifact_upload.return_value = {
        "uploadUrl": "https://upload",
        "objectKey": "key-1",
    }
    api.finalize_artifact_upload.return_value = {
        "id": "build-1",
        "resourceSpec": {"tasks": {}},
    }
    api.save_endpoint.return_value = {"id": "ep-1"}
    return api


class TestArtifactContents:
    # image-only endpoints stay bound to the environment for routing, and
    # that binding delivers the build artifact to their workers
    def test_image_only_app_artifact_holds_only_the_manifest(self, tmp_path):
        _write_private_project(tmp_path)
        app = App("e2e")
        Queue(app=app, name="mock", image=IMAGE)

        artifact = build_artifact(app, tmp_path, output=tmp_path / "out.tar.gz")

        assert _artifact_members(artifact) == [MANIFEST_MEMBER]

    def test_shared_artifact_omits_each_image_start_command(self, tmp_path):
        # every endpoint in the environment receives the same artifact, so a
        # credential in one queue's args must not reach a sibling image
        app = App("e2e")
        owner = Queue(app=app, name="owner", image=IMAGE, args=CREDENTIALED_ARGS)
        Queue(app=app, name="sibling", image="third/party:1")

        artifact = build_artifact(app, tmp_path, output=tmp_path / "out.tar.gz")

        with tarfile.open(artifact) as tar:
            manifest_text = tar.extractfile(MANIFEST_MEMBER).read().decode()
        assert CREDENTIAL not in manifest_text
        assert "dockerArgs" not in manifest_text
        payload = _deployed_endpoint_input(app, owner.spec, "env-1", "b-1", "3.12")
        assert payload["template"]["dockerArgs"] == CREDENTIALED_ARGS

    async def test_image_only_app_deploy_uploads_only_the_manifest(self, tmp_path):
        _write_private_project(tmp_path)
        app = App("e2e")
        Queue(app=app, name="mock", image=IMAGE)
        api = _deploy_api()
        uploaded: list[list[str]] = []

        async def capture(url, path, progress=None):
            uploaded.append(_artifact_members(path))

        api.upload_tarball.side_effect = capture

        await deploy_app(app, tmp_path, api=api)

        assert uploaded == [[MANIFEST_MEMBER]]

    def test_app_with_a_runtime_resource_still_ships_its_source(self, tmp_path):
        _write_private_project(tmp_path)
        app = App("e2e")
        Queue(app=app, name="mock", image=IMAGE)

        @app.task(name="work", cpu="cpu3c-1-2")
        def work():
            pass

        with patch(
            "runpod.apps.deploy.build_environment",
            return_value=BuildResult(env_dir=tmp_path / "env"),
        ):
            artifact = build_artifact(app, tmp_path, output=tmp_path / "out.tar.gz")

        assert "proprietary.py" in _artifact_members(artifact)
