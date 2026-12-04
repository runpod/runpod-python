"""worker image resources: an existing worker image runs its own handler.

app.worker_image deploys a prebuilt worker image as a queue endpoint
without a decorated function. the image's own start command (or the one
given in args) runs; jobs carry plain input the image's handler reads.
"""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from runpod.apps import App
from runpod.apps.app import _clear_registry
from runpod.apps.deploy import _deployed_endpoint_input, build_manifest
from runpod.apps.dev import DevSession, _endpoint_input
from runpod.apps.errors import InvalidResourceError
from runpod.apps.spec import ResourceKind, ResourceSpec
from runpod.apps.targets import LiveTarget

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
        self.output = output if output is not None else {"ok": True}

    async def invoke(self, payload, *, timeout=None):
        self.payloads.append(payload)
        return self.output

    async def submit(self, payload):
        self.payloads.append(payload)
        return {"id": "job-1", "status": "IN_QUEUE"}


class TestRegistration:
    def test_registers_queue_resource_for_the_image(self):
        app = App("e2e")

        worker = app.worker_image(name="mock", image=IMAGE, gpu="ADA_24")

        assert app.resources["mock"] is worker
        assert worker.spec.kind is ResourceKind.QUEUE
        assert worker.spec.image == IMAGE
        assert worker.spec.image_only is True
        assert worker.spec.docker_args is None

    def test_keeps_start_command(self):
        app = App("e2e")

        worker = app.worker_image(name="mock", image=IMAGE, args=START_COMMAND)

        assert worker.spec.docker_args == START_COMMAND

    def test_passes_scaling_settings_through(self):
        app = App("e2e")

        worker = app.worker_image(
            name="mock", image=IMAGE, workers=(0, 3), idle_timeout=5
        )

        assert worker.spec.workers == (0, 3)
        assert worker.spec.idle_timeout == 5

    @pytest.mark.parametrize("image", [None, "", "   "])
    def test_requires_an_image(self, image):
        app = App("e2e")

        with pytest.raises(InvalidResourceError, match="image"):
            app.worker_image(name="mock", image=image)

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


class TestDeployPayload:
    def test_runs_the_start_command_instead_of_the_runtime(self):
        app = App("e2e")
        worker = app.worker_image(name="mock", image=IMAGE, args=START_COMMAND)

        payload = _deployed_endpoint_input(app, worker.spec, "env-1", "b-1", "3.12")

        assert payload["template"]["imageName"] == IMAGE
        assert payload["template"]["dockerArgs"] == START_COMMAND
        assert "RUNPOD_RUNTIME_KIND" not in _env(payload)

    def test_without_args_keeps_the_image_command(self):
        app = App("e2e")
        worker = app.worker_image(name="mock", image=IMAGE)

        payload = _deployed_endpoint_input(app, worker.spec, "env-1", "b-1", "3.12")

        assert payload["template"]["dockerArgs"] == ""

    def test_carries_user_env(self):
        app = App("e2e")
        worker = app.worker_image(name="mock", image=IMAGE, env={"MODE": "fast"})

        payload = _deployed_endpoint_input(app, worker.spec, "env-1", "b-1", "3.12")

        assert _env(payload)["MODE"] == "fast"

    def test_manifest_marks_the_resource_image_only(self, tmp_path: Path):
        app = App("e2e")
        app.worker_image(name="mock", image=IMAGE, args=START_COMMAND)

        manifest = build_manifest(app, tmp_path)

        (entry,) = manifest["resources"]
        assert entry["imageOnly"] is True
        assert entry["dockerArgs"] == START_COMMAND
        assert "module" not in entry


class TestDevPayload:
    def test_runs_the_start_command_instead_of_the_runtime(self):
        app = App("e2e")
        worker = app.worker_image(name="mock", image=IMAGE, args=START_COMMAND)

        payload = _endpoint_input(app, worker.spec)

        assert payload["template"]["imageName"] == IMAGE
        assert payload["template"]["dockerArgs"] == START_COMMAND
        assert "RUNPOD_RUNTIME_KIND" not in _env(payload)

    def test_does_not_hand_the_account_key_to_the_image(self, monkeypatch):
        monkeypatch.setenv("RUNPOD_API_KEY", "secret-key")
        app = App("e2e")
        worker = app.worker_image(name="mock", image=IMAGE)

        payload = _endpoint_input(app, worker.spec)

        assert "RUNPOD_API_KEY" not in _env(payload)

    async def test_session_registers_a_raw_target(self):
        app = App("e2e")
        app.worker_image(name="mock", image=IMAGE)
        api = AsyncMock()
        api.list_my_endpoints.return_value = []
        api.save_endpoint.return_value = {"id": "ep-new"}

        await DevSession([app], api=api).start()

        target = app._dev_targets["mock"]
        assert target.endpoint_id == "ep-new"
        assert target.raw is True


class TestRawLiveTarget:
    def test_returns_worker_output_unchanged(self):
        target = LiveTarget("ep-1", "mock", raw=True)
        output = {"success": True, "value": 3}

        assert target.unwrap({"status": "COMPLETED", "output": output}) == output


class TestInvocation:
    async def test_remote_sends_plain_input(self, monkeypatch):
        app = App("e2e")
        worker = app.worker_image(name="mock", image=IMAGE)
        target = FakeTarget(output={"echo": "hi"})
        monkeypatch.setattr(app, "_resolve", AsyncMock(return_value=target))

        result = await worker.remote.aio(prompt="hi")

        assert result == {"echo": "hi"}
        assert target.payloads == [{"input": {"prompt": "hi"}}]

    async def test_spawn_returns_a_job(self, monkeypatch):
        app = App("e2e")
        worker = app.worker_image(name="mock", image=IMAGE)
        target = FakeTarget()
        monkeypatch.setattr(app, "_resolve", AsyncMock(return_value=target))

        job = await worker.spawn.aio(prompt="hi")

        assert job.id == "job-1"
        assert target.payloads == [{"input": {"prompt": "hi"}}]

    async def test_options_ride_with_the_job(self, monkeypatch):
        app = App("e2e")
        worker = app.worker_image(name="mock", image=IMAGE)
        target = FakeTarget()
        monkeypatch.setattr(app, "_resolve", AsyncMock(return_value=target))

        await worker.with_options(execution_timeout=30).remote.aio(prompt="hi")

        assert target.payloads == [
            {"input": {"prompt": "hi"}, "policy": {"executionTimeout": 30}}
        ]

    async def test_resolves_through_the_app(self, monkeypatch):
        app = App("e2e")
        worker = app.worker_image(name="mock", image=IMAGE)
        resolve = AsyncMock(return_value=FakeTarget())
        monkeypatch.setattr(app, "_resolve", resolve)

        await worker.remote.aio(prompt="hi")

        resolve.assert_awaited_once_with(worker.spec)

    def test_remote_blocks_for_the_result_outside_async(self, monkeypatch):
        app = App("e2e")
        worker = app.worker_image(name="mock", image=IMAGE)
        target = FakeTarget(output="hello")
        monkeypatch.setattr(app, "_resolve", AsyncMock(return_value=target))

        assert worker.remote(mock_return="hello") == "hello"
