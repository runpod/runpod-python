"""required records and empty REST response contracts."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from runpod.api import ctl_commands
from runpod.api.rest import AsyncRESTClient, RESTClient
from runpod.api.routes import Route
from runpod.error import QueryError


@pytest.mark.parametrize(
    "response", [None, [], "invalid"], ids=["empty", "list", "text"]
)
@pytest.mark.parametrize(
    "command,args,kwargs",
    [
        pytest.param(ctl_commands.get_gpus, (), {}, id="get-gpus"),
        pytest.param(ctl_commands.get_gpu, ("gpu",), {}, id="get-gpu"),
        pytest.param(ctl_commands.get_pods, (), {}, id="get-pods"),
        pytest.param(
            ctl_commands.create_pod,
            ("pod", "image"),
            {"gpu_type_id": "gpu"},
            id="create-pod",
        ),
        pytest.param(ctl_commands.stop_pod, ("pod",), {}, id="stop-pod"),
        pytest.param(ctl_commands.resume_pod, ("pod",), {}, id="resume-pod"),
        pytest.param(
            ctl_commands.create_template,
            ("template", "image"),
            {},
            id="create-template",
        ),
        pytest.param(ctl_commands.get_endpoints, (), {}, id="get-endpoints"),
        pytest.param(
            ctl_commands.create_endpoint,
            ("endpoint", "template"),
            {},
            id="create-endpoint",
        ),
        pytest.param(
            ctl_commands.update_endpoint_template,
            ("endpoint", "template"),
            {},
            id="update-endpoint-template",
        ),
        pytest.param(
            ctl_commands.create_container_registry_auth,
            ("registry", "user", "synthetic-password"),
            {},
            id="create-registry-auth",
        ),
        pytest.param(
            ctl_commands.create_pod,
            ("pod",),
            {
                "gpu_type_id": "gpu",
                "template_id": "template",
                "volume_mount_path": "/workspace",
            },
            id="read-template-mounts",
        ),
    ],
)
def test_required_record_commands_reject_empty_or_non_object_responses(
    command, args, kwargs, response
):
    with patch("runpod.api.ctl_commands.run_rest_request", return_value=response):
        with pytest.raises(QueryError, match="expected a JSON object response"):
            command(*args, **kwargs)


@pytest.mark.parametrize(
    "command,args,expected",
    [
        pytest.param(ctl_commands.get_pod, ("pod",), None, id="get-pod"),
        pytest.param(ctl_commands.terminate_pod, ("pod",), None, id="terminate-pod"),
        pytest.param(
            ctl_commands.delete_container_registry_auth,
            ("registry",),
            True,
            id="delete-registry-auth",
        ),
    ],
)
def test_optional_and_void_commands_accept_empty_responses(command, args, expected):
    with patch("runpod.api.ctl_commands.run_rest_request", return_value=None):
        assert command(*args) is expected


def test_update_user_settings_accepts_empty_write_response():
    user = {"id": "user"}
    with (
        patch("runpod.api.ctl_commands.run_rest_request", return_value=None),
        patch("runpod.api.ctl_commands.get_user", return_value=user) as get_user,
    ):
        assert (
            ctl_commands.update_user_settings("ssh-ed25519 key", api_key="key") is user
        )
    get_user.assert_called_once_with(api_key="key")


@pytest.mark.parametrize("status", [200, 204])
def test_sync_rest_empty_get_returns_none(status):
    response = MagicMock(status_code=status, headers={}, content=b"")
    session = MagicMock()
    session.request.return_value = response

    with RESTClient(
        "synthetic-key", base_url="https://example.test", session=session
    ) as client:
        assert client.request(Route("GET", "/v2/pods/pod")) is None

    response.json.assert_not_called()
    response.close.assert_called_once()
    session.close.assert_not_called()


@pytest.mark.parametrize("status", [200, 204])
async def test_async_rest_empty_get_returns_none(status):
    response = MagicMock(status=status, headers={})
    response.read = AsyncMock(return_value=b"")
    response.json = AsyncMock()
    session = MagicMock(closed=False)
    session.request.return_value.__aenter__.return_value = response

    async with AsyncRESTClient(
        "synthetic-key", base_url="https://example.test", session=session
    ) as client:
        assert await client.request(Route("GET", "/v2/pods/pod")) is None

    response.json.assert_not_awaited()
    session.request.return_value.__aexit__.assert_awaited_once()
    session.close.assert_not_called()
