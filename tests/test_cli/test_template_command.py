"""tests for reusable template commands."""

import json
from unittest.mock import call, patch

import pytest
from click.shell_completion import ShellComplete
from click.testing import CliRunner
from requests import ConnectionError

from runpod import error
from runpod.rp_cli.main import cli
from runpod.user_agent import USER_AGENT

TEMPLATE = {
    "id": "tpl1",
    "name": "Worker",
    "image": "example/worker:1",
    "disk": 20,
    "serverless": False,
    "public": False,
    "env": {"MODEL": "small", "KEEP": "yes"},
    "mounts": {"persistent": {"size": 50, "path": "/models"}},
    "ports": ["8000/http"],
    "cmd": ["python", "worker.py"],
    "entrypoint": [],
    "registry": None,
}


def invoke(*args, **kwargs):
    return CliRunner().invoke(cli, ["template", *args], **kwargs)


@pytest.fixture
def rest():
    with patch(
        "runpod.rp_cli.template.run_rest_request", return_value=TEMPLATE
    ) as mock:
        yield mock


@pytest.fixture
def listing():
    with patch("runpod.rp_cli.template.list_all", return_value=[TEMPLATE]) as mock:
        yield mock


def test_list_table_and_json(listing):
    result = invoke("list")
    assert result.exit_code == 0, result.output
    for value in ("tpl1", "Worker", "example/worker:1", "SERVERLESS"):
        assert value in result.output
    result = invoke("list", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [TEMPLATE]
    assert listing.call_args_list == [call("/v2/templates", "templates")] * 2


@pytest.mark.parametrize("source", ["official", "verified", "community"])
def test_public_catalog(source, listing):
    result = invoke("list", "--type", source, "--json")
    assert result.exit_code == 0, result.output
    listing.assert_called_once_with(
        "/v2/catalog/templates", "templates", {"source": source}
    )


def test_all_catalogs_deduplicate(listing):
    result = invoke("list", "--type", "all", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [TEMPLATE]
    assert listing.call_count == 4
    assert listing.call_args_list == [
        call("/v2/templates", "templates"),
        call("/v2/catalog/templates", "templates", {"source": "official"}),
        call("/v2/catalog/templates", "templates", {"source": "verified"}),
        call("/v2/catalog/templates", "templates", {"source": "community"}),
    ]


@pytest.mark.parametrize("term", ["TPL", "workER", "EXAMPLE"])
def test_search_matches_id_name_and_image(term, listing):
    result = invoke("list", "--search", term, "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [TEMPLATE]


def test_no_search_matches(listing):
    result = invoke("list", "--search", "missing")
    assert result.exit_code == 0, result.output
    assert "no templates match" in result.output


def test_list_empty(listing):
    listing.return_value = []
    result = invoke("list", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == []


def test_list_pagination():
    with patch("runpod.api.rest.run_rest_request") as request:
        request.side_effect = [
            {
                "templates": [TEMPLATE],
                "pagination": {"hasNextPage": True, "nextCursor": "next"},
            },
            {
                "templates": [{**TEMPLATE, "id": "tpl2"}],
                "pagination": {"hasNextPage": False},
            },
        ]
        result = invoke("list", "--json")
    assert result.exit_code == 0, result.output
    assert [row["id"] for row in json.loads(result.output)] == ["tpl1", "tpl2"]
    assert request.call_args == call(
        "GET",
        "/v2/templates",
        params={"cursor": "next"},
        api_key=None,
        user_agent=USER_AGENT,
    )
    assert request.call_args_list == [
        call("GET", "/v2/templates", params={}, api_key=None, user_agent=USER_AGENT),
        call(
            "GET",
            "/v2/templates",
            params={"cursor": "next"},
            api_key=None,
            user_agent=USER_AGENT,
        ),
    ]


def test_get_json_and_human_output(rest):
    result = invoke("get", "tpl1", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == TEMPLATE
    result = invoke("get", "tpl1")
    assert result.exit_code == 0, result.output
    assert "MODEL" in result.output
    assert "small" not in result.output
    rest.assert_called_with("GET", "/v2/templates/tpl1")


def test_get_picker(rest, listing):
    with patch("runpod.rp_cli.template.pick", return_value="tpl1") as pick:
        result = invoke("get")
    assert result.exit_code == 0, result.output
    pick.assert_called_once_with("template", [("tpl1", "Worker")], "pass TEMPLATE_ID")


def test_get_requires_id_noninteractive(rest, listing):
    result = invoke("get")
    assert result.exit_code == 2
    assert "pass TEMPLATE_ID" in result.output
    rest.assert_not_called()


def test_create_minimal(rest):
    result = invoke("create", "--name", "test", "--image", "example/worker:1", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == TEMPLATE
    rest.assert_called_once_with(
        "POST", "/v2/templates", json={"name": "test", "image": "example/worker:1"}
    )


def test_create_container_settings(rest):
    result = invoke(
        "create",
        "--name",
        "test",
        "--image",
        "image",
        "--disk",
        "30",
        "--pod",
        "--private",
        "--port",
        "8000/http",
        "--port",
        "22/tcp",
        "--env",
        "MODEL=a=b",
        "--env",
        "EMPTY=",
        "--cmd",
        'python "my worker.py"',
        "--entrypoint",
        "/usr/bin/env",
        "--volume-size",
        "50",
    )
    assert result.exit_code == 0, result.output
    body = rest.call_args.kwargs["json"]
    assert body == {
        "name": "test",
        "image": "image",
        "disk": 30,
        "serverless": False,
        "public": False,
        "ports": ["8000/http", "22/tcp"],
        "env": {"MODEL": "a=b", "EMPTY": ""},
        "cmd": ["python", "my worker.py"],
        "entrypoint": ["/usr/bin/env"],
        "mounts": {"persistent": {"size": 50, "path": "/workspace"}},
    }


def test_create_serverless(rest):
    result = invoke("create", "--name", "worker", "--image", "image", "--serverless")
    assert result.exit_code == 0, result.output
    assert rest.call_args.kwargs["json"] == {
        "name": "worker",
        "image": "image",
        "serverless": True,
    }


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--name", "test"],
        ["--image", "image"],
        ["--name", " ", "--image", "image"],
        ["--name", "test", "--image", " "],
        ["--name", "test", "--image", "image", "--disk", "0"],
        ["--name", "test", "--image", "image", "--env", "INVALID"],
        ["--name", "test", "--image", "image", "--cmd", "'"],
        ["--name", "test", "--image", "image", "--volume-size", "1"],
        ["--name", "test", "--image", "image", "--volume-path", "/data"],
        [
            "--name",
            "test",
            "--image",
            "image",
            "--volume-size",
            "20",
            "--volume-path",
            "relative",
        ],
        ["--name", "test", "--image", "image", "--serverless", "--volume-size", "20"],
    ],
)
def test_invalid_create_does_not_mutate(args, rest):
    result = invoke("create", *args)
    assert result.exit_code == 2, result.output
    rest.assert_not_called()


def test_update_only_supplied_settings(rest):
    result = invoke(
        "update", "tpl1", "--name", "renamed", "--pod", "--private", "--json"
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == TEMPLATE
    rest.assert_called_once_with(
        "PATCH",
        "/v2/templates/tpl1",
        json={
            "name": "renamed",
            "serverless": False,
            "public": False,
        },
    )


def test_update_environment_merges_and_unsets(rest):
    result = invoke("update", "tpl1", "--env", "MODEL=large", "--unset-env", "KEEP")
    assert result.exit_code == 0, result.output
    assert rest.call_args_list == [
        call("GET", "/v2/templates/tpl1"),
        call("PATCH", "/v2/templates/tpl1", json={"env": {"MODEL": "large"}}),
    ]


def test_unset_last_environment_key_sends_empty_object(rest):
    result = invoke("update", "tpl1", "--unset-env", "MODEL", "--unset-env", "KEEP")
    assert result.exit_code == 0, result.output
    assert rest.call_args.kwargs["json"] == {"env": {}}


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--volume-size", "100"], {"size": 100, "path": "/models"}),
        (["--volume-path", "/workspace"], {"size": 50, "path": "/workspace"}),
    ],
)
def test_update_volume_preserves_unspecified_setting(args, expected, rest):
    result = invoke("update", "tpl1", *args)
    assert result.exit_code == 0, result.output
    assert rest.call_args.kwargs["json"] == {"mounts": {"persistent": expected}}


def test_update_serverless_rejects_persistent_volume(rest):
    rest.return_value = {**TEMPLATE, "serverless": True}
    result = invoke("update", "tpl1", "--volume-size", "20")
    assert result.exit_code == 2
    rest.assert_called_once_with("GET", "/v2/templates/tpl1")


def test_clear_ports_and_commands(rest):
    result = invoke(
        "update",
        "tpl1",
        "--clear-ports",
        "--cmd",
        "",
        "--entrypoint",
        "",
        "--registry",
        "",
    )
    assert result.exit_code == 0, result.output
    assert rest.call_args.kwargs["json"] == {
        "ports": [],
        "cmd": [],
        "entrypoint": [],
        "registry": None,
    }


def test_registry_resolves_name(rest):
    with patch(
        "runpod.rp_cli.options.list_all",
        return_value=[{"id": "reg1", "name": "private"}],
    ):
        result = invoke("update", "tpl1", "--registry", "private")
    assert result.exit_code == 0, result.output
    assert rest.call_args.kwargs["json"] == {"registry": "reg1"}


def test_unknown_registry_does_not_mutate(rest):
    with patch("runpod.rp_cli.options.list_all", return_value=[]):
        result = invoke("update", "tpl1", "--registry", "missing")
    assert result.exit_code == 1
    assert "Error: unknown registry credential 'missing'" in result.output
    rest.assert_not_called()


@pytest.mark.parametrize("name", ["", " "])
def test_empty_update_name_does_not_mutate(name, rest):
    result = invoke("update", "tpl1", "--name", name)
    assert result.exit_code == 2
    assert "--name cannot be empty" in result.output
    rest.assert_not_called()


@pytest.mark.parametrize("args", [[], ["--port", "8000/http", "--clear-ports"]])
def test_invalid_update_does_not_mutate(args, rest):
    result = invoke("update", "tpl1", *args)
    assert result.exit_code == 2
    rest.assert_not_called()


def test_delete_requires_confirmation(rest):
    result = invoke("delete", "tpl1")
    assert result.exit_code == 2
    assert "--yes" in result.output
    rest.assert_not_called()


def test_delete_yes(rest):
    result = invoke("delete", "tpl1", "--yes")
    assert result.exit_code == 0, result.output
    rest.assert_called_once_with("DELETE", "/v2/templates/tpl1")


def test_delete_declined(rest):
    with patch("runpod.rp_cli.output.interactive", return_value=True):
        result = invoke("delete", "tpl1", input="n\n")
    assert result.exit_code == 1
    rest.assert_not_called()


@pytest.mark.parametrize("command", ["get", "update", "delete"])
def test_ids_are_encoded(command, rest):
    args = {"get": [], "update": ["--name", "name"], "delete": ["--yes"]}[command]
    result = invoke(command, "a/b?c", *args)
    assert result.exit_code == 0, result.output
    assert rest.call_args.args[1] == "/v2/templates/a%2Fb%3Fc"


@pytest.mark.parametrize(
    "failure",
    [
        error.QueryError("not found", status_code=404),
        error.AuthenticationError("not authorized"),
        ConnectionError("offline"),
    ],
)
def test_api_errors_are_readable(failure, rest):
    rest.side_effect = failure
    result = invoke("get", "tpl1")
    assert result.exit_code == 1
    assert "Error:" in result.output
    assert "Traceback" not in result.output


def test_catalog_failure_is_not_silent(listing):
    listing.side_effect = error.QueryError("forbidden", status_code=403)
    result = invoke("list", "--type", "all", "--json")
    assert result.exit_code == 1
    assert "forbidden" in result.output


def test_template_completion(listing):
    complete = ShellComplete(cli, {}, "rp", "_RP_COMPLETE")
    assert [
        item.value for item in complete.get_completions(["template", "get"], "tpl")
    ] == ["tpl1"]
