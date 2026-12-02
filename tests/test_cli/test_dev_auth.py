"""login diagnostics for native app dev sessions."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

import runpod
from runpod.apps.app import _clear_registry
from runpod.apps.entrypoint import _clear_entrypoints
from runpod.error import AuthenticationError
from runpod.rp_cli.main import cli


@pytest.fixture
def project(tmp_path, monkeypatch):
    _clear_registry()
    _clear_entrypoints()
    monkeypatch.delenv("RUNPOD_API_KEY", raising=False)
    monkeypatch.delenv("RUNPOD_DEV_SESSION", raising=False)
    monkeypatch.setattr(runpod, "api_key", None)
    target = tmp_path / "hello.py"
    target.write_text(
        "import runpod\n"
        'app = runpod.App("hello")\n'
        '@app.queue(cpu="cpu3c-1-2")\n'
        "def hello():\n"
        '    return "hello"\n'
    )
    with patch("aiohttp.ClientSession") as network:
        network.side_effect = AssertionError("network forbidden")
        yield target
        network.assert_not_called()
    _clear_registry()
    _clear_entrypoints()
    for name, module in list(sys.modules.items()):
        source = getattr(module, "__file__", None)
        if source and Path(source).resolve().is_relative_to(tmp_path):
            sys.modules.pop(name, None)


@pytest.mark.parametrize("once", [False, True])
@pytest.mark.parametrize("key", [None, ""])
def test_missing_credentials_explain_how_to_log_in(project, monkeypatch, once, key):
    monkeypatch.setattr(runpod, "api_key", key)
    args = ["flash", "dev", str(project)]
    if once:
        args.append("--once")

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 1
    assert "not logged in. run `rp login` to sign in" in result.output
    assert "RUNPOD_API_KEY" in result.output
    assert "No API key provided" not in result.output
    assert "rp flash login" not in result.output
    assert "Traceback" not in result.output


def test_rejected_credentials_keep_the_authentication_error(project, monkeypatch):
    monkeypatch.setattr(runpod, "api_key", "test-key-not-a-real-credential")
    message = "Unauthorized request, please check your API key."
    with patch(
        "runpod.apps.api.AppsApiClient.list_my_endpoints",
        new=AsyncMock(side_effect=AuthenticationError(message)),
    ):
        result = CliRunner().invoke(cli, ["flash", "dev", "--once", str(project)])

    assert result.exit_code == 1
    assert f"Error: {message}" in result.output
    assert "not logged in" not in result.output
    assert "test-key-not-a-real-credential" not in result.output


def test_non_authentication_errors_keep_the_original_diagnostic(project):
    with patch(
        "runpod.apps.api.AppsApiClient.list_my_endpoints",
        new=AsyncMock(side_effect=RuntimeError("service unavailable")),
    ):
        result = CliRunner().invoke(cli, ["flash", "dev", "--once", str(project)])

    assert result.exit_code == 1
    assert "Error: service unavailable" in result.output
    assert "not logged in" not in result.output
