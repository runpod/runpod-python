"""Tests for runpod.serverless.modules.rp_fastapi.py"""

# pylint: disable=protected-access

import asyncio
import os
import unittest
from unittest.mock import MagicMock, Mock, patch

import pytest
import requests

import runpod
from runpod.serverless.modules import rp_fastapi


class TestFastAPI(unittest.TestCase):
    """Tests the FastAPI"""

    def setUp(self) -> None:
        self.handler = Mock()
        self.handler.return_value = {"result": "success"}

        self.error_handler = Mock()
        self.error_handler.side_effect = Exception("test error")

    def test_realtime_concurrency_above_one_runs_single_process(self):
        """
        Concurrency above 1 must not reach uvicorn as workers: uvicorn exits at
        startup when workers > 1 is combined with an app object.
        """
        module_location = "runpod.serverless.modules.rp_fastapi"
        env = {"RUNPOD_REALTIME_PORT": "1111", "RUNPOD_REALTIME_CONCURRENCY": "2"}
        with (
            patch.dict(os.environ, env),
            patch(f"{module_location}.Heartbeat.start_ping", Mock()),
            patch(f"{module_location}.uvicorn", Mock()) as mock_uvicorn,
            patch(f"{module_location}.log") as mock_log,
        ):
            runpod.serverless.start({"handler": self.handler})

        mock_uvicorn.run.assert_called_once()
        assert mock_uvicorn.run.call_args.kwargs["workers"] == 1
        mock_log.warn.assert_called_once()
        assert "import string" in mock_log.warn.call_args.args[0]

    def test_single_concurrency_does_not_warn(self):
        """A concurrency of 1 is the supported case and stays quiet."""
        module_location = "runpod.serverless.modules.rp_fastapi"
        with (
            patch(f"{module_location}.Heartbeat.start_ping", Mock()),
            patch(f"{module_location}.uvicorn", Mock()) as mock_uvicorn,
            patch(f"{module_location}.log") as mock_log,
        ):
            rp_fastapi.WorkerAPI({"handler": self.handler}).start_uvicorn(
                api_concurrency=1
            )

        assert mock_uvicorn.run.call_args.kwargs["workers"] == 1
        mock_log.warn.assert_not_called()

    def test_start_serverless_with_realtime(self):
        """
        Tests the start_serverless() method with the realtime option.
        """
        module_location = "runpod.serverless.modules.rp_fastapi"
        with (
            patch(f"{module_location}.Heartbeat.start_ping", Mock()) as mock_ping,
            patch(f"{module_location}.FastAPI", Mock()) as mock_fastapi,
            patch(f"{module_location}.APIRouter", return_value=Mock()) as mock_router,
            patch(f"{module_location}.uvicorn", Mock()) as mock_uvicorn,
        ):
            rp_fastapi.RUNPOD_REALTIME_PORT = "1111"
            rp_fastapi.RUNPOD_ENDPOINT_ID = "test_endpoint_id"

            os.environ["RUNPOD_REALTIME_PORT"] = "1111"
            os.environ["RUNPOD_ENDPOINT_ID"] = "test_endpoint_id"

            runpod.serverless.start({"handler": self.handler})

            self.assertTrue(mock_ping.called)

            self.assertTrue(mock_fastapi.called)
            self.assertTrue(mock_router.called)

            self.assertTrue(rp_fastapi.RUNPOD_ENDPOINT_ID == "test_endpoint_id")
            self.assertTrue(mock_router.return_value.add_api_route.called)

            self.assertTrue(mock_uvicorn.run.called)

            os.environ.pop("RUNPOD_REALTIME_PORT")
            os.environ.pop("RUNPOD_ENDPOINT_ID")

    def test_worker_api_attaches_ping_mirror(self):
        """WorkerAPI attaches a PingJobMirror to job_list and passes the same
        instance to the ping; job tracking then syncs it. Regression guard for
        the API-mode ping reporting job_id=None (PR #517 review)."""
        module_location = "runpod.serverless.modules.rp_fastapi"
        with (
            patch(f"{module_location}.Heartbeat.start_ping", Mock()) as mock_ping,
            patch(f"{module_location}.FastAPI", Mock()),
            patch(f"{module_location}.APIRouter", return_value=Mock()),
            patch(f"{module_location}.uvicorn", Mock()),
        ):
            rp_fastapi.job_list.clear()
            rp_fastapi.job_list._mirror = None

            rp_fastapi.WorkerAPI({"handler": self.handler})

            # The ping received a mirror, and it is the one attached to job_list.
            self.assertTrue(mock_ping.called)
            passed_mirror = mock_ping.call_args[0][0]
            self.assertIsNotNone(passed_mirror)
            self.assertIs(rp_fastapi.job_list._mirror, passed_mirror)

            # Tracking a job in API mode now syncs into the mirror.
            rp_fastapi.job_list.add("api_job_1")
            self.assertIn("api_job_1", passed_mirror.get())

            rp_fastapi.job_list.clear()
            rp_fastapi.job_list._mirror = None

    def test_webhook_sender_success(self):
        """Test the webhook sender when the request is successful."""
        module_location = "runpod.serverless.modules.rp_fastapi.requests.Session.post"

        with patch(module_location, new_callable=MagicMock) as mock_post:
            # Simulate a successful response
            mock_post.return_value.status_code = 200

            # Call the function
            success = rp_fastapi._send_webhook("test_webhook", {"test": "output"})
            assert success is True

    def test_webhook_sender_failure(self):
        """Test the webhook sender when the request fails."""
        module_location = "runpod.serverless.modules.rp_fastapi.requests.Session.post"

        with patch(module_location, new_callable=MagicMock) as mock_post:
            # Configure the mock to simulate a failure (e.g., a 500 status code)
            mock_post.return_value.raise_for_status.side_effect = requests.HTTPError()
            mock_post.return_value.status_code = 500

            # Call the function
            success = rp_fastapi._send_webhook("test_webhook", {"test": "output"})
            assert success is False

    @pytest.mark.asyncio
    def test_run(self):
        """
        Tests the _run() method.
        """

        module_location = "runpod.serverless.modules.rp_fastapi"
        with (
            patch(f"{module_location}.Heartbeat.start_ping", Mock()) as mock_ping,
            patch(f"{module_location}.FastAPI", Mock()),
            patch(f"{module_location}.APIRouter", return_value=Mock()),
            patch(f"{module_location}.uvicorn", Mock()),
            patch(f"{module_location}.uuid.uuid4", return_value="123"),
        ):
            job_object = rp_fastapi.Job(
                id="test_job_id", input={"test_input": "test_input"}
            )

            default_input_object = rp_fastapi.DefaultRequest(
                input={"test_input": "test_input"}
            )

            # Test with handler
            worker_api = rp_fastapi.WorkerAPI({"handler": self.handler})

            run_return = asyncio.run(worker_api._realtime(job_object))
            assert run_return == {"output": {"result": "success"}}

            debug_run_return = asyncio.run(worker_api._sim_run(default_input_object))
            assert debug_run_return == {"id": "test-123", "status": "IN_PROGRESS"}

            self.assertTrue(mock_ping.called)

            # Test with generator handler
            def generator_handler(job):
                del job
                yield {"result": "success"}

            generator_worker_api = rp_fastapi.WorkerAPI({"handler": generator_handler})
            generator_run_return = asyncio.run(
                generator_worker_api._sim_run(default_input_object)
            )
            assert generator_run_return == {"id": "test-123", "status": "IN_PROGRESS"}

    @pytest.mark.asyncio
    def test_runsync(self):
        """
        Tests the _runsync() method.
        """

        module_location = "runpod.serverless.modules.rp_fastapi"
        with (
            patch(f"{module_location}.FastAPI", Mock()),
            patch(f"{module_location}.APIRouter", return_value=Mock()),
            patch(f"{module_location}.uvicorn", Mock()),
            patch(f"{module_location}.uuid.uuid4", return_value="123"),
            patch(f"{module_location}.threading") as mock_threading,
        ):
            default_input_object = rp_fastapi.DefaultRequest(
                input={"test_input": "test_input"}
            )

            input_object_with_webhook = rp_fastapi.DefaultRequest(
                input={"test_input": "test_input"}, webhook="test_webhook"
            )

            # Test with handler
            worker_api = rp_fastapi.WorkerAPI({"handler": self.handler})

            runsync_return = asyncio.run(worker_api._sim_runsync(default_input_object))
            assert runsync_return == {
                "id": "test-123",
                "status": "COMPLETED",
                "output": {"result": "success"},
            }

            # Test with generator handler
            def generator_handler(job):
                del job
                yield {"result": "success"}

            generator_worker_api = rp_fastapi.WorkerAPI({"handler": generator_handler})
            generator_runsync_return = asyncio.run(
                generator_worker_api._sim_runsync(default_input_object)
            )
            assert generator_runsync_return == {
                "id": "test-123",
                "status": "COMPLETED",
                "output": [{"result": "success"}],
            }

            # Test with error handler
            error_worker_api = rp_fastapi.WorkerAPI({"handler": self.error_handler})
            error_runsync_return = asyncio.run(
                error_worker_api._sim_runsync(default_input_object)
            )
            assert "error" in error_runsync_return

            # Test webhook caller sent with full cloud-parity payload
            asyncio.run(worker_api._sim_runsync(input_object_with_webhook))
            assert mock_threading.Thread.called
            webhook_kwargs = mock_threading.Thread.call_args
            webhook_payload = webhook_kwargs[1]["args"][1] if "args" in webhook_kwargs[1] else webhook_kwargs[0][0][1] if webhook_kwargs[0] else webhook_kwargs[1]["args"][1]
            # Extract payload from the positional args passed to Thread(target=..., args=(...))
            call_args = mock_threading.Thread.call_args
            payload = call_args.kwargs.get("args", call_args[1].get("args", (None, None)))[1]
            assert "id" in payload
            assert payload["status"] == "COMPLETED"
            assert "input" in payload
            assert "webhook" in payload
            assert "delayTime" in payload
            assert "executionTime" in payload
            assert "output" in payload

            # Test webhook fires on error too (fixes #410)
            mock_threading.reset_mock()
            error_input_with_webhook = rp_fastapi.DefaultRequest(
                input={"test_input": "test_input"}, webhook="test_webhook"
            )
            error_worker_api_wh = rp_fastapi.WorkerAPI({"handler": self.error_handler})
            asyncio.run(error_worker_api_wh._sim_runsync(error_input_with_webhook))
            assert mock_threading.Thread.called, "Webhook must fire on failed jobs"
            call_args = mock_threading.Thread.call_args
            payload = call_args.kwargs.get("args", call_args[1].get("args", (None, None)))[1]
            assert payload["status"] == "FAILED"
            assert "error" in payload

    @pytest.mark.asyncio
    def test_stream(self):
        """
        Tests the _stream() method.
        """

        module_location = "runpod.serverless.modules.rp_fastapi"
        with (
            patch(f"{module_location}.FastAPI", Mock()),
            patch(f"{module_location}.APIRouter", return_value=Mock()),
            patch(f"{module_location}.uvicorn", Mock()),
            patch(f"{module_location}.uuid.uuid4", return_value="123"),
            patch(f"{module_location}.threading") as mock_threading,
        ):
            default_input_object = rp_fastapi.DefaultRequest(
                input={"test_input": "test_input"}
            )

            input_object_with_webhook = rp_fastapi.DefaultRequest(
                input={"test_input": "test_input"}, webhook="test_webhook"
            )

            worker_api = rp_fastapi.WorkerAPI({"handler": self.handler})

            # Add job to job_list
            asyncio.run(worker_api._sim_run(default_input_object))

            stream_return = asyncio.run(worker_api._sim_stream("test_job_id"))
            assert stream_return == {
                "id": "test_job_id",
                "status": "FAILED",
                "error": "Job ID not found",
            }

            stream_return = asyncio.run(worker_api._sim_stream("test-123"))
            assert stream_return == {
                "id": "test-123",
                "status": "FAILED",
                "error": "Stream not supported, handler must be a generator.",
            }

            # Test with generator handler
            def generator_handler(job):
                del job
                yield {"result": "success"}

            generator_worker_api = rp_fastapi.WorkerAPI({"handler": generator_handler})
            generator_stream_return = asyncio.run(
                generator_worker_api._sim_stream("test-123")
            )
            assert generator_stream_return == {
                "id": "test-123",
                "status": "COMPLETED",
                "stream": [{"output": {"result": "success"}}],
            }

            # Test webhook caller sent
            asyncio.run(generator_worker_api._sim_run(input_object_with_webhook))
            asyncio.run(generator_worker_api._sim_stream("test-123"))
            assert mock_threading.Thread.called

    @pytest.mark.asyncio
    def test_status(self):
        """
        Tests the _status() method.
        """

        module_location = "runpod.serverless.modules.rp_fastapi"
        with (
            patch(f"{module_location}.FastAPI", Mock()),
            patch(f"{module_location}.APIRouter", return_value=Mock()),
            patch(f"{module_location}.uvicorn", Mock()),
            patch(f"{module_location}.uuid.uuid4", return_value="123"),
            patch(f"{module_location}.threading") as mock_threading,
        ):
            worker_api = rp_fastapi.WorkerAPI({"handler": self.handler})

            default_input_object = rp_fastapi.DefaultRequest(
                input={"test_input": "test_input"}
            )

            input_object_with_webhook = rp_fastapi.DefaultRequest(
                input={"test_input": "test_input"}, webhook="test_webhook"
            )

            # Add job to job_list
            asyncio.run(worker_api._sim_run(default_input_object))

            status_return = asyncio.run(worker_api._sim_status("test_job_id"))
            assert status_return == {
                "id": "test_job_id",
                "status": "FAILED",
                "error": "Job ID not found",
            }

            status_return = asyncio.run(worker_api._sim_status("test-123"))
            assert status_return == {
                "id": "test-123",
                "status": "COMPLETED",
                "output": {"result": "success"},
            }

            # Test webhook caller sent with full cloud-parity payload
            asyncio.run(worker_api._sim_run(input_object_with_webhook))
            asyncio.run(worker_api._sim_status("test-123"))
            assert mock_threading.Thread.called
            call_args = mock_threading.Thread.call_args
            payload = call_args.kwargs.get("args", call_args[1].get("args", (None, None)))[1]
            assert "id" in payload
            assert payload["status"] == "COMPLETED"
            assert "input" in payload
            assert "webhook" in payload
            assert "delayTime" in payload
            assert "executionTime" in payload

            # Test with generator handler
            def generator_handler(job):
                del job
                yield {"result": "success"}

            generator_worker_api = rp_fastapi.WorkerAPI({"handler": generator_handler})
            asyncio.run(generator_worker_api._sim_run(default_input_object))
            generator_stream_return = asyncio.run(
                generator_worker_api._sim_status("test-123")
            )
            assert generator_stream_return == {
                "id": "test-123",
                "status": "COMPLETED",
                "output": [{"result": "success"}],
            }

            # Test with error handler
            error_worker_api = rp_fastapi.WorkerAPI({"handler": self.error_handler})
            asyncio.run(error_worker_api._sim_run(default_input_object))
            error_status_return = asyncio.run(error_worker_api._sim_status("test-123"))
            assert "error" in error_status_return


# Import modules that only the fastapi[all] / uvicorn[standard] extras
# install, including their transitive dependencies. The opentelemetry
# namespace is shared with opentelemetry-api (a core fastapi dependency),
# so only the extras-only subpackages are blocked.
EXTRAS_ONLY_MODULES = (
    "agent_detector",
    "detect_installer",
    "dns",
    "dotenv",
    "email_validator",
    "fastapi_cli",
    "fastapi_cloud_cli",
    "fastar",
    "google",
    "httpcore",
    "httpcore2",
    "httptools",
    "httpx",
    "httpx2",
    "itsdangerous",
    "jinja2",
    "markupsafe",
    "multipart",
    "opentelemetry.exporter",
    "opentelemetry.proto",
    "opentelemetry.sdk",
    "opentelemetry.semconv",
    "pydantic_extra_types",
    "pydantic_settings",
    "python_multipart",
    "rich_toolkit",
    "rignore",
    "sentry_sdk",
    "shellingham",
    "truststore",
    "typer",
    "uvloop",
    "watchfiles",
    "websockets",
    "yaml",
)


def _requirement_closure(root, extras=frozenset()):
    """Distribution names reachable from root[extras] via installed metadata.

    Distributions that are not installed are kept in the result but not
    expanded, since their own requirements cannot be read.
    """
    from importlib import metadata

    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    seen = set()
    pending = [(root, frozenset(extras))]
    while pending:
        name, wanted = pending.pop()
        key = (canonicalize_name(name), wanted)
        if key in seen:
            continue
        seen.add(key)
        try:
            requirements = metadata.requires(name) or []
        except metadata.PackageNotFoundError:
            continue
        envs = [{"extra": extra} for extra in (wanted or {""})]
        for raw in requirements:
            req = Requirement(raw)
            if req.marker and not any(req.marker.evaluate(env) for env in envs):
                continue
            pending.append((req.name, frozenset(req.extras)))
    return {name for name, _ in seen}


def _module_owners():
    """Map every installed dotted module path to the distributions providing it.

    Covers nested paths, so a namespace package shared by several
    distributions (such as opentelemetry) is split into its subpackages.
    """
    from importlib import metadata

    from packaging.utils import canonicalize_name

    owners = {}
    for dist in metadata.distributions():
        name = canonicalize_name(dist.metadata["Name"])
        for file in dist.files or []:
            parts = file.parts
            if not parts or parts[0] == ".." or parts[-1].endswith(".pth"):
                continue
            stem = parts[-1].split(".")[0]
            dotted = [*parts[:-1], stem]
            for depth in range(1, len(dotted) + 1):
                if not all(part.isidentifier() for part in dotted[:depth]):
                    break
                owners.setdefault(".".join(dotted[:depth]), set()).add(name)
    return owners


def test_extras_only_modules_cover_installed_fastapi_extras():
    """Every installed module that only fastapi[all] supplies is blocked.

    The smoke test below proves the server runs without the extras, but only
    for modules it blocks. If the test environment installs a package that a
    clean `pip install runpod` would not, and the module list misses it, a
    runtime import of that package would pass here and fail for users. A
    module counts as blocked when it or one of its parent packages is listed.
    """
    extras_only = _requirement_closure("fastapi", {"all"}) - _requirement_closure(
        "runpod"
    )
    owners = _module_owners()

    def is_extras_only_root(module):
        parent = module.rpartition(".")[0]
        return owners[module] <= extras_only and not (
            parent and owners[parent] <= extras_only
        )

    def is_blocked(module):
        parts = module.split(".")
        return any(
            ".".join(parts[:depth]) in EXTRAS_ONLY_MODULES
            for depth in range(1, len(parts) + 1)
        )

    unblocked = {
        module
        for module in owners
        if not module.split(".")[-1].startswith("_")
        and is_extras_only_root(module)
        and not is_blocked(module)
    }
    assert unblocked == set()


# Hard bounds for the live-server smoke test, in seconds.
SMOKE_STEP_TIMEOUT = 10
SMOKE_PROCESS_TIMEOUT = 60


def test_worker_api_serves_runsync_without_fastapi_extras():
    """A real Uvicorn server runs the lifespan and answers /runsync on localhost.

    The server runs in a child process with the extras-only modules blocked,
    so it needs only plain fastapi and uvicorn and serves HTTP with h11. It
    listens on an ephemeral 127.0.0.1 port and shuts down after one request.
    Every wait is bounded so a hang fails the test instead of stalling CI.
    """
    import json
    import os
    import subprocess
    import sys

    blocked = ", ".join(repr(name) for name in EXTRAS_ONLY_MODULES)
    script = (
        "import sys\n"
        f"for name in ({blocked},): sys.modules[name] = None\n"
        "import http.client, json, socket, threading, time, uvicorn\n"
        "from runpod.serverless.modules.rp_fastapi import WorkerAPI\n"
        f"step_timeout = {SMOKE_STEP_TIMEOUT}\n"
        "api = WorkerAPI({'handler': lambda job: {'echo': job['input']}})\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "sock.bind(('127.0.0.1', 0))\n"
        "port = sock.getsockname()[1]\n"
        "config = uvicorn.Config(api.rp_app, log_level='warning', lifespan='on')\n"
        "server = uvicorn.Server(config)\n"
        "thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]})\n"
        "thread.start()\n"
        "deadline = time.monotonic() + step_timeout\n"
        "while not server.started and thread.is_alive() and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
        "try:\n"
        "    assert server.started, 'server did not start'\n"
        "    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=step_timeout)\n"
        "    body = json.dumps({'input': {'x': 1}})\n"
        "    conn.request('POST', '/runsync', body, {'Content-Type': 'application/json'})\n"
        "    resp = conn.getresponse()\n"
        "    protocol = config.http_protocol_class.__name__\n"
        "    payload = {'status': resp.status, 'body': json.loads(resp.read())}\n"
        "    print(json.dumps({**payload, 'protocol': protocol}))\n"
        "    conn.close()\n"
        "finally:\n"
        "    server.should_exit = True\n"
        "    thread.join(step_timeout)\n"
        "assert not thread.is_alive(), 'server did not shut down'\n"
    )
    env = {key: val for key, val in os.environ.items() if not key.startswith("RUNPOD_")}
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=SMOKE_PROCESS_TIMEOUT,
    )
    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout.strip().splitlines()[-1])
    assert response["protocol"] == "H11Protocol"
    assert response["status"] == 200
    assert response["body"]["status"] == "COMPLETED"
    assert response["body"]["output"] == {"echo": {"x": 1}}
