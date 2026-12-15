import asyncio
import hashlib
from collections import deque
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp import web

from runpod import AsyncioSandbox, Sandbox
from runpod.error import AuthenticationError, QueryError, RateLimitError
from runpod.sandbox import SandboxExecutionError, SandboxStartupTimeout
from tests.test_sandbox import sandbox_peer


@pytest_asyncio.fixture
async def direct():
    server = SimpleNamespace(requests=[], health=deque(), replies=deque(), files={})

    async def handle(request):
        body = await request.json() if request.path == "/exec" else await request.read()
        server.requests.append(
            (request.method, request.path, request.headers.get("Authorization"), body)
        )
        if request.path == "/health":
            if server.health:
                return web.Response(status=server.health.popleft())
            return web.json_response({"service": "runpod-fileserver", "status": "ok"})
        if server.replies:
            return server.replies.popleft()
        if request.path == "/exec":
            return web.json_response(
                {
                    "stdout": "out",
                    "stderr": "err",
                    "exit_code": 0,
                    "timed_out": False,
                    "truncated": False,
                    "duration_ms": 3,
                }
            )
        if request.path == "/files":
            path = request.query["path"]
            if request.method == "PUT":
                assert request.content_type == "application/octet-stream"
                server.files[path] = body
                return web.json_response(
                    {
                        "path": path,
                        "size": len(body),
                        "sha256": hashlib.sha256(body).hexdigest(),
                    }
                )
            content = server.files[path]
            return web.Response(
                body=content,
                headers={"X-Content-SHA256": hashlib.sha256(content).hexdigest()},
            )
        return web.Response(status=404)

    app = web.Application()
    app.router.add_route("*", "/{route}", handle)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        server.url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        server.ports = [
            {
                "port": 8080,
                "protocol": "http",
                "url": "https://unused.invalid",
                "fileApi": False,
            },
            {"port": 19124, "protocol": "http", "url": server.url, "fileApi": True},
        ]
        with sandbox_peer() as peer:
            server.control = peer
            create = peer.create_record

            def create_with_token(body):
                record = create(body)
                record["ports"] = server.ports
                return {**record, "sandboxToken": "test-sandbox-token"}

            peer.create_record = create_with_token
            yield server
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_direct_exec_and_files_survive_refresh_and_reconnect(direct, tmp_path):
    source, target = tmp_path / "src.txt", tmp_path / "dst"
    source.write_bytes(bytes(range(256)) * 2000)
    remote = "/work/+ ?&%=é.bin"

    def run():
        with Sandbox(**direct.control.options) as sandbox:
            assert sandbox.sandbox_token == "test-sandbox-token"
            assert sandbox.sandbox_token not in repr(sandbox.refresh())
            sandbox.upload_file(source, remote)
            result = sandbox.exec(
                ["python", "-"],
                work_dir="work",
                env={"KEY": "value"},
                stdin="print(1)",
                timeout_seconds=100,
                check=True,
            )
            assert result.output == "outerr"
            assert (result.exit_code, result.duration_ms, result.timed_out) == (
                0,
                3,
                False,
            )
            with Sandbox.get(
                sandbox.id,
                sandbox_token=sandbox.sandbox_token,
                **direct.control.options,
            ) as borrowed:
                borrowed.download_file(remote, target)
            sandbox.exec(["detached"], background=True)

    await asyncio.to_thread(run)
    assert target.read_bytes() == direct.files[remote] == source.read_bytes()
    assert direct.control.executed == [["detached"]]
    assert all(
        headers["Authorization"] == "Bearer sandbox-test-key"
        for *_, headers in direct.control.requests
    )
    assert direct.requests == [
        ("GET", "/health", None, b""),
        ("PUT", "/files", "Bearer test-sandbox-token", source.read_bytes()),
        (
            "POST",
            "/exec",
            "Bearer test-sandbox-token",
            {
                "command": ["python", "-"],
                "work_dir": "work",
                "env": {"KEY": "value"},
                "stdin": "print(1)",
                "timeout_seconds": 100,
            },
        ),
        ("GET", "/health", None, b""),
        ("GET", "/files", "Bearer test-sandbox-token", b""),
    ]


@pytest.mark.asyncio
async def test_waits_for_port_and_health_before_running_once(direct):
    direct.ports = []
    direct.health.append(502)
    async with AsyncioSandbox(**direct.control.options) as sandbox:
        direct.control.records[sandbox.id]["ports"] = [
            {"port": 19124, "protocol": "http", "url": direct.url}
        ]
        result = await sandbox.exec(["run"])
        assert result.exit_code == 0
        assert [path for _, path, *_ in direct.requests] == [
            "/health",
            "/health",
            "/exec",
        ]
        assert direct.requests[-1][-1] == {"command": ["run"]}
        assert not direct.control.executed


@pytest.mark.asyncio
async def test_file_api_marker_takes_priority_over_port_number(direct):
    direct.ports = [
        {"port": 19124, "protocol": "http", "url": "https://unused.invalid"},
        {"port": 9000, "protocol": "http", "url": direct.url, "fileApi": True},
    ]
    async with AsyncioSandbox(**direct.control.options) as sandbox:
        assert (await sandbox.exec(["run"])).exit_code == 0
        assert direct.requests[-1][1] == "/exec"


@pytest.mark.asyncio
async def test_insecure_origin_and_reserved_port_are_rejected(direct):
    with pytest.raises(ValueError, match="reserved"):
        Sandbox(ports={19124: "http"})
    direct.ports[-1]["url"] = "http://unused.invalid"
    async with AsyncioSandbox(**direct.control.options) as sandbox:
        with pytest.raises(ValueError, match="HTTPS"):
            await sandbox.exec(["run"])
        assert not direct.requests
        assert not direct.control.executed


@pytest.mark.asyncio
async def test_missing_token_and_explicit_non_file_port_never_receive_credentials(
    direct, tmp_path
):
    direct.ports[-1]["fileApi"] = False
    async with AsyncioSandbox(**direct.control.options) as sandbox:
        with pytest.raises(SandboxStartupTimeout):
            await sandbox.exec(["run"], startup_timeout=0.05)
        async with await AsyncioSandbox.get(
            sandbox.id, **direct.control.options
        ) as borrowed:
            with pytest.raises(AuthenticationError, match="sandbox_token"):
                await borrowed.download_file("/test", tmp_path / "dest")
            with pytest.raises(ValueError, match="sandbox_token"):
                await borrowed.exec(["run"], stdin="input")
        assert not direct.requests
        assert not direct.control.executed


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [None, 17])
async def test_direct_exec_preserves_failure_details(direct, exit_code):
    direct.replies.append(
        web.json_response(
            {
                "stdout": "partial",
                "stderr": "message",
                "exit_code": exit_code,
                "timed_out": exit_code is None,
                "duration_ms": 999,
                "truncated": True,
            }
        )
    )
    async with AsyncioSandbox(**direct.control.options) as sandbox:
        with pytest.raises(SandboxExecutionError) as caught:
            await sandbox.exec(["run"], timeout_seconds=1, check=True)
        result = caught.value.result
        assert result.exit_code == exit_code
        assert result.timed_out == (exit_code is None)
        assert result.truncated and result.error
        assert (result.stdout, result.stderr, result.duration_ms) == (
            "partial",
            "message",
            999,
        )
        with pytest.raises(ValueError, match="100"):
            await sandbox.exec(["run"], timeout_seconds=101)
        with pytest.raises(ValueError, match="foreground"):
            await sandbox.exec(["run"], background=True, env={"K": "V"})


@pytest.mark.asyncio
async def test_direct_failures_never_redirect_retry_or_fall_back(direct):
    direct.replies.extend(
        [
            web.Response(status=307, headers={"Location": direct.url + "/redirected"}),
            web.Response(status=401),
            web.json_response(
                {"detail": "busy"}, status=429, headers={"Retry-After": "1"}
            ),
            web.json_response({"code": "sandbox_starting"}, status=409),
            web.Response(status=502),
            web.json_response({"exit_code": 0}),
        ]
    )
    async with AsyncioSandbox(**direct.control.options) as sandbox:
        for exc in (
            QueryError,
            AuthenticationError,
            RateLimitError,
            QueryError,
            QueryError,
            QueryError,
        ):
            with pytest.raises(exc) as caught:
                await sandbox.exec(["side-effect"])
            if exc is RateLimitError:
                assert caught.value.retry_after == 1
        assert not direct.control.executed
        assert [path for _, path, *_ in direct.requests] == ["/health"] + ["/exec"] * 6


@pytest.mark.asyncio
async def test_download_verifies_before_replacing_destination(direct, tmp_path):
    target = tmp_path / "destination"
    target.write_bytes(b"original")
    direct.replies.extend(
        [
            web.Response(body=b"incomplete", headers={"X-Content-SHA256": "bad"}),
            web.Response(body=b"no digest"),
        ]
    )
    async with AsyncioSandbox(**direct.control.options) as sandbox:
        with pytest.raises(QueryError, match="checksum"):
            await sandbox.download_file("file", target)
        assert target.read_bytes() == b"original"
        assert list(tmp_path.iterdir()) == [target]
        await sandbox.download_file("file", target)
        assert target.read_bytes() == b"no digest"
