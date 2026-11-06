import json
import shlex
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from runpod import error
from runpod.rp_cli import pod as pod_module
from runpod.rp_cli.main import cli
from runpod.user_agent import USER_AGENT

GPUS = [
    {
        "id": "NVIDIA H100 80GB HBM3",
        "name": "H100 SXM",
        "price": {"secure": 3.99, "community": 2.69},
        "maxCount": {"secure": 8, "community": 1},
        "secure": True,
        "community": True,
        "availability": "LOW",
        "dataCenters": [
            {"id": "US-TX-3", "availability": "LOW"},
            {"id": "EU-RO-1", "availability": "LOW"},
        ],
    },
    {
        "id": "NVIDIA H100 NVL",
        "name": "H100 NVL",
        "price": {"secure": 3.19, "community": 2.59},
        "maxCount": {"secure": 1, "community": 10},
        "secure": True,
        "community": True,
        "availability": "HIGH",
        "dataCenters": [{"id": "US-TX-3", "availability": "HIGH"}],
    },
    {
        "id": "NVIDIA H100 PCIe",
        "name": "H100 PCIe",
        "price": {"secure": 2.39, "community": 1.99},
        "maxCount": {"secure": 8, "community": 8},
        "secure": True,
        "community": True,
        "availability": "LOW",
        "dataCenters": [{"id": "US-TX-3", "availability": "LOW"}],
    },
    {
        "id": "NVIDIA GeForce RTX 4090",
        "name": "RTX 4090",
        "price": {"secure": 0.69, "community": 0.34},
        "maxCount": {"secure": 8, "community": 8},
        "secure": True,
        "community": True,
        "availability": "NONE",
    },
]

CPUS = [
    {
        "id": "cpu3c",
        "name": "Compute-Optimized",
        "group": "CPU3",
        "vcpu": {"min": 2, "max": 32},
    },
    {
        "id": "cpu5g",
        "name": "General Purpose",
        "group": "CPU5",
        "vcpu": {"min": 4, "max": 32},
    },
]

DATACENTERS = [
    {"id": "EU-RO-1", "region": "EUROPE"},
    {"id": "EU-CZ-1", "region": "EUROPE"},
    {"id": "US-TX-3", "region": "NORTH_AMERICA"},
]

POD = {
    "id": "pod123",
    "name": "trainer",
    "status": "RUNNING",
    "actions": ["stop", "restart", "terminate"],
    "image": "runpod/pytorch:latest",
    "args": "",
    "disk": 50,
    "ports": ["8888/http", "22/tcp"],
    "env": {"PRIVATE_SETTING": "redacted-test-value", "MODEL": "llama"},
    "mounts": {"network": [{"volumeId": "vol1", "path": "/data"}]},
    "gpu": {"id": "NVIDIA H100 80GB HBM3", "count": 2, "vcpuCount": 32, "memory": 250},
    "cloud": "SECURE",
    "dataCenterId": "EU-RO-1",
    "cudaVersion": "12.8",
    "cost": 7.98,
    "locked": False,
    "globalNetworking": {"enabled": True, "internalDns": "pod123.runpod.internal"},
    "ssh": {
        "proxy": {"command": "ssh pod123-abc@ssh.runpod.io"},
        "direct": {"command": "ssh root@1.2.3.4 -p 40022"},
    },
    "runtime": {
        "ports": [
            {"private": 22, "public": 40022, "type": "tcp", "ip": "1.2.3.4"},
            {"private": 8888, "public": None, "type": "http", "ip": None},
        ],
        "uptime": 3725,
    },
    "createdAt": "2026-10-19T20:00:00Z",
    "startedAt": "2026-10-19T20:01:00Z",
}

STOPPED = {
    "id": "pod456",
    "name": "box",
    "status": "EXITED",
    "actions": ["start", "terminate"],
    "image": "ubuntu:24.04",
    "cpu": {"id": "cpu3c", "vcpuCount": 4, "memory": 8},
    "cost": 0,
}


class FakeApi:
    def __init__(self, routes=None):
        self.calls = []
        self.routes = {
            ("GET", "/v2/pods"): {
                "pods": [POD, STOPPED],
                "pagination": {"hasNextPage": False, "nextCursor": None},
            },
            ("GET", "/v2/pods/pod123"): POD,
            ("GET", "/v2/account/ssh-keys"): {"keys": ["redacted-test-key"]},
            ("GET", "/v2/registries"): {
                "registries": [{"id": "reg1", "name": "ghcr"}],
                "pagination": {"hasNextPage": False, "nextCursor": None},
            },
            ("GET", "/v2/network-volumes"): {
                "networkVolumes": [
                    {"id": "vol1", "name": "data", "dataCenter": "EU-RO-1"}
                ],
                "pagination": {"hasNextPage": False, "nextCursor": None},
            },
            ("GET", "/v2/network-volumes/vol1"): {
                "id": "vol1",
                "dataCenter": "EU-RO-1",
            },
            ("GET", "/v2/network-volumes/gv1"): error.QueryError(
                "not found", status_code=404
            ),
            ("GET", "/v2/global-volumes/gv1"): {"id": "gv1", "name": "shared"},
            ("GET", "/v2/global-volumes"): {
                "globalVolumes": [{"id": "gv1", "name": "shared"}],
                "pagination": {"hasNextPage": False, "nextCursor": None},
            },
            ("POST", "/v2/pods"): {**POD, "status": "PROVISIONING"},
            ("PATCH", "/v2/pods/pod123"): POD,
            ("POST", "/v2/pods/pod123/action"): POD,
            ("POST", "/v2/pods/pod456/action"): {**STOPPED, "status": "STARTING"},
            ("DELETE", "/v2/pods/pod123"): None,
            **(routes or {}),
        }

    def __call__(
        self, method, path, params=None, json=None, *, api_key=None, user_agent=USER_AGENT
    ):
        assert api_key is None
        assert user_agent == USER_AGENT
        self.calls.append((method, path, params, json))
        response = self.routes[(method, path)]
        if isinstance(response, list):
            return response.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def body(self, method, path):
        return next(call[3] for call in self.calls if call[:2] == (method, path))

    def made(self, method, path):
        return any(call[:2] == (method, path) for call in self.calls)


@pytest.fixture(autouse=True)
def cli_environment(monkeypatch):
    from runpod.rp_cli import console as ui

    monkeypatch.setattr(ui.console, "_width", 200)
    monkeypatch.setattr(pod_module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        "requests.request",
        MagicMock(side_effect=AssertionError("unexpected HTTP request")),
    )


def _invoke(args, api=None, gpus=GPUS, interactive=False, input=None):
    api = api or FakeApi()
    with (
        patch("runpod.rp_cli.pod.run_rest_request", api),
        patch("runpod.rp_cli.volume.run_rest_request", api),
        patch("runpod.api.rest.run_rest_request", api),
        patch("runpod.rp_cli.compute.list_gpus", return_value=gpus) as list_gpus,
        patch("runpod.rp_cli.compute.list_cpus", return_value=CPUS) as list_cpus,
        patch("runpod.rp_cli.compute.list_datacenters", return_value=DATACENTERS),
        patch("runpod.rp_cli.pod.interactive", return_value=interactive),
        patch("runpod.rp_cli.output.interactive", return_value=interactive),
    ):
        result = CliRunner().invoke(cli, ["pod", *args], input=input)
    result.api, result.list_gpus, result.list_cpus = api, list_gpus, list_cpus
    return result


def _create(args, api=None, gpus=GPUS):
    result = _invoke(["create", *args], api=api, gpus=gpus)
    assert result.exit_code == 0, result.output
    return result, result.api.body("POST", "/v2/pods")


class TestList:
    def test_table(self):
        result = _invoke(["list"])
        assert result.exit_code == 0, result.output
        assert "pod123" in result.output and "pod456" in result.output
        assert "2x NVIDIA H100 80GB HBM3" in result.output
        assert "cpu3c 4 vcpu" in result.output
        assert "$7.98/hr" in result.output
        assert result.api.calls[0][2] == {}

    def test_filters(self):
        result = _invoke(["list", "--name", "BO", "--status", "exited", "--json"])
        assert [p["id"] for p in json.loads(result.stdout)] == ["pod456"]
        result = _invoke(["list", "--status", "running", "--json"])
        assert [p["id"] for p in json.loads(result.stdout)] == ["pod123"]

    def test_cluster_pods_and_empty(self):
        api = FakeApi(
            {
                ("GET", "/v2/pods"): {
                    "pods": [],
                    "pagination": {"hasNextPage": False, "nextCursor": None},
                }
            }
        )
        result = _invoke(["list", "--include-cluster-pods"], api=api)
        assert "no pods" in result.output
        assert api.calls[0][2] == {"includeClusterPods": "true"}

    @pytest.mark.parametrize("runtime", [None, {}, {"uptime": 0}])
    @pytest.mark.parametrize("as_json", [False, True])
    def test_filters_use_displayed_status(self, runtime, as_json):
        starting = {**POD, "id": "starting-pod", "runtime": runtime}
        api = FakeApi(
            {
                ("GET", "/v2/pods"): {
                    "pods": [POD, starting],
                    "pagination": {"hasNextPage": False, "nextCursor": None},
                }
            }
        )
        for status, expected, excluded in (
            ("starting", "starting-pod", "pod123"),
            ("running", "pod123", "starting-pod"),
        ):
            result = _invoke(
                ["list", "--status", status, *(["--json"] if as_json else [])], api=api
            )
            assert result.exit_code == 0, result.output
            if as_json:
                assert [p["id"] for p in json.loads(result.stdout)] == [expected]
            else:
                assert expected in result.stdout
                assert excluded not in result.stdout

    def test_api_error_is_clean(self):
        api = FakeApi({("GET", "/v2/pods"): error.AuthenticationError("Unauthorized")})
        result = _invoke(["list"], api=api)
        assert result.exit_code == 1
        assert "Error: Unauthorized" in result.output


class TestGet:
    def test_fields_and_connection_info(self):
        result = _invoke(["get", "pod123"])
        assert result.exit_code == 0, result.output
        output = result.output
        assert "ssh pod123-abc@ssh.runpod.io" in output
        assert "ssh root@1.2.3.4 -p 40022" in output
        assert "https://pod123-8888.proxy.runpod.net" in output
        assert "1.2.3.4:40022 -> 22" in output
        assert "network vol1 at /data" in output
        assert "pod123.runpod.internal" in output
        assert "32 vcpu, 250GB ram" in output
        assert "MODEL, PRIVATE_SETTING" in output
        assert "redacted-test-value" not in output
        assert "1h 2m" in output

    @pytest.mark.parametrize(
        "runtime, status, uptime",
        [(None, "starting", None), ({"uptime": 0}, "starting", None)]
        + [({"uptime": 65}, "running", "1m 5s"), ({"uptime": 9}, "running", "9s")],
    )
    def test_status_follows_container(self, runtime, status, uptime):
        api = FakeApi({("GET", "/v2/pods/pod123"): {**POD, "runtime": runtime}})
        result = _invoke(["get", "pod123"], api=api)
        assert f"status          {status}" in result.output
        if uptime:
            assert f"uptime          {uptime}" in result.output

    def test_other_shapes(self):
        pod = {
            **STOPPED,
            "mounts": {
                "persistent": {"size": 20, "path": "/workspace"},
                "global": [{"volumeId": "gv1"}],
            },
            "globalNetworking": {"enabled": False},
        }
        api = FakeApi({("GET", "/v2/pods/pod456"): pod})
        result = _invoke(["get", "pod456"], api=api)
        assert "persistent 20GB at /workspace" in result.output
        assert "global gv1 at -" in result.output
        assert "cpu3c 4 vcpu" in result.output

    def test_json(self):
        result = _invoke(["get", "pod123", "--json"])
        assert json.loads(result.stdout) == POD

    def test_missing_id_without_tty(self):
        result = _invoke(["get"])
        assert result.exit_code == 2
        assert "pass a POD_ID" in result.output

    def test_picker(self):
        with patch("InquirerPy.inquirer.fuzzy") as fuzzy:
            fuzzy.return_value.execute.return_value = "pod123"
            result = _invoke(["get"], interactive=True)
        assert result.exit_code == 0, result.output
        choices = fuzzy.call_args.kwargs["choices"]
        assert [choice.value for choice in choices] == ["pod123", "pod456"]
        assert choices[0].name == "trainer  running"


class TestCreateGpu:
    def test_ticket_example(self):
        result, body = _create(
            [
                "trainer",
                "--gpu",
                "h100:2",
                "--image",
                "runpod/pytorch:latest",
                "--region",
                "eu",
                "--ssh",
            ]
        )
        assert body == {
            "name": "trainer",
            "image": "runpod/pytorch:latest",
            "dataCenterIds": ["EU-RO-1", "EU-CZ-1"],
            "gpu": {"id": "NVIDIA H100 80GB HBM3", "count": 2},
            "startSsh": True,
        }
        assert "'h100' matches 3 gpu types; using H100 SXM" in result.output
        assert "low stock, $7.98/hr" in result.output
        assert "no ssh keys" not in result.output
        assert "created pod trainer (pod123)" in result.output
        assert result.list_gpus.call_args.kwargs == {
            "product": "POD",
            "count": 2,
            "cloud": "SECURE",
            "cuda_versions": [],
            "min_cuda_version": None,
        }

    @pytest.mark.parametrize(
        "options, expected",
        [
            ([], "NVIDIA H100 NVL"),
            (["--gpu-count", "2"], "NVIDIA H100 PCIe"),
            (["--data-center", "EU-RO-1"], "NVIDIA H100 80GB HBM3"),
        ],
    )
    def test_selects_stock_then_price_within_placement(self, options, expected):
        _, body = _create(["a", "--gpu", "h100", "--image", "x", *options])
        assert body["gpu"]["id"] == expected

    def test_unique_match_used_directly(self):
        result, body = _create(["a", "--gpu", "4090", "--image", "x", "--json"])
        assert body["gpu"] == {"id": "NVIDIA GeForce RTX 4090", "count": 1}
        assert "matches" not in result.output
        assert "no secure stock for 1x RTX 4090" in result.stderr
        assert json.loads(result.stdout)["id"] == "pod123"

    def test_gpu_settings(self):
        _, body = _create(
            [
                "a",
                "--gpu",
                "h100 nvl",
                "--cloud",
                "COMMUNITY",
                "--gpu-count",
                "4",
                "--cuda",
                ">=12.4",
                "--min-ram-per-gpu",
                "32",
                "--min-vcpu-per-gpu",
                "8",
                "--image",
                "x",
            ]
        )
        assert body["cloud"] == "COMMUNITY"
        assert body["gpu"] == {
            "id": "NVIDIA H100 NVL",
            "count": 4,
            "minCudaVersion": "12.4",
            "minRamPerGpu": 32,
            "minVcpuCountPerGpu": 8,
        }

    def test_exact_cuda(self):
        result, body = _create(
            ["a", "--gpu", "4090", "--cuda", "12.4,12.8", "--image", "x"]
        )
        assert body["gpu"]["allowedCudaVersions"] == ["12.4", "12.8"]
        assert result.list_gpus.call_args.kwargs["cuda_versions"] == ["12.4", "12.8"]

    def test_ssh_without_keys_warns(self):
        api = FakeApi({("GET", "/v2/account/ssh-keys"): {"keys": []}})
        result, body = _create(["a", "--gpu", "4090", "--image", "x", "--ssh"], api=api)
        assert body["startSsh"] is True
        assert "no ssh keys" in result.output


class TestCreateCpu:
    @pytest.mark.parametrize(
        "flavor, options, requested, expected",
        [("cpu5g", [], None, 4), ("cpu3c", ["--vcpu", "8"], 8, 8)],
    )
    def test_vcpu_resolution(self, flavor, options, requested, expected):
        result, body = _create(["box", "--cpu", flavor, "--image", "ubuntu", *options])
        assert body["cpu"] == {"id": flavor, "vcpuCount": expected}
        assert result.list_cpus.call_args.kwargs == {
            "product": "POD",
            "vcpu_count": requested,
        }


class TestCreateContainer:
    def test_every_container_field(self):
        _, body = _create(
            shlex.split(
                """a --gpu 4090 --template tpl1 -e A=1 --env B=x=y
                -p 8888/http --port 22/tcp --disk 40 --args 'bash start.sh'
                --cmd "python -m train --lr '1e-4'" --entrypoint '/bin/sh -c'
                --registry ghcr --global-networking --jupyter --persistent-volume 100"""
            )
        )
        assert body == {
            "name": "a",
            "templateId": "tpl1",
            "args": "bash start.sh",
            "cmd": ["python", "-m", "train", "--lr", "1e-4"],
            "entrypoint": ["/bin/sh", "-c"],
            "disk": 40,
            "ports": ["8888/http", "22/tcp"],
            "registry": "reg1",
            "globalNetworking": True,
            "env": {"A": "1", "B": "x=y"},
            "mounts": {"persistent": {"size": 100, "path": "/workspace"}},
            "gpu": {"id": "NVIDIA GeForce RTX 4090", "count": 1},
            "startJupyter": True,
        }

    def test_network_volume_sets_its_data_center(self):
        _, body = _create(
            [
                "a",
                "--gpu",
                "h100",
                "--image",
                "x",
                "--volume",
                "vol1",
                "--volume",
                "gv1:/g",
            ]
        )
        assert body["mounts"] == {
            "network": [{"volumeId": "vol1", "path": "/workspace"}],
            "global": [{"volumeId": "gv1", "path": "/g"}],
        }
        assert body["dataCenterIds"] == ["EU-RO-1"]
        assert body["gpu"]["id"] == "NVIDIA H100 80GB HBM3"

    def test_regions_and_data_centers_merge(self):
        _, body = _create(
            [
                "a",
                "--gpu",
                "4090",
                "--image",
                "x",
                "--region",
                "eu-ro",
                "--data-center",
                "EU-RO-1",
                "--data-center",
                "US-TX-3",
                "--volume",
                "vol1:/data",
            ]
        )
        assert body["dataCenterIds"] == ["EU-RO-1", "US-TX-3"]
        assert body["mounts"]["network"] == [{"volumeId": "vol1", "path": "/data"}]


class TestCreateValidation:
    @pytest.mark.parametrize("option", ["--cmd", "--entrypoint"])
    @pytest.mark.parametrize("value", ["python 'unclosed", 'python "unclosed'])
    def test_malformed_command_quoting(self, option, value):
        result = _invoke(
            ["create", "a", "--gpu", "4090", "--image", "x", option, value]
        )
        assert result.exit_code == 2
        assert f"Invalid value for {option}" in result.output
        assert not result.api.made("POST", "/v2/pods")

    @pytest.mark.parametrize(
        "args, message",
        [
            (["a", "--gpu", "h100:2", "--gpu-count", "3", "--image", "x"], "conflicts"),
            (["a", "--gpu", "4090", "--image", "x", "--env", "NOPE"], "use KEY=VALUE"),
            (
                ["a", "--gpu", "4090", "--image", "x", "--persistent-volume", "big"],
                "size is in GB",
            ),
            (
                ["a", "--gpu", "4090", "--image", "x", "--volume", "vol1:"],
                "VALUE[:PATH]",
            ),
            (
                ["a", "--gpu", "4090", "--cpu", "cpu3c", "--image", "x"],
                "either --gpu or --cpu",
            ),
            (["a", "--image", "x"], "pass --gpu"),
            (
                ["a", "--cpu", "cpu3c", "--cuda", "12.4", "--image", "x"],
                "apply to gpu pods",
            ),
            (["a", "--gpu", "4090", "--vcpu", "4", "--image", "x"], "--vcpu applies"),
            (["a", "--gpu", "4090"], "pass --image or --template"),
            (["--gpu", "4090", "--image", "x"], "pass a NAME"),
        ],
    )
    def test_usage_errors(self, args, message):
        result = _invoke(["create", *args])
        assert result.exit_code == 2
        assert message in result.output
        assert not result.api.made("POST", "/v2/pods")

    @pytest.mark.parametrize(
        "options, message",
        [
            (["--gpu", "h100:9"], "offers 9 per pod on secure cloud"),
            (["--gpu", "b9000"], "unknown gpu 'b9000'"),
            (
                ["--gpu", "4090", "--registry", "nope"],
                "unknown registry credential 'nope'",
            ),
        ],
    )
    def test_resolution_errors(self, options, message):
        result = _invoke(["create", "a", "--image", "x", *options])
        assert result.exit_code == 1
        assert message in result.output
        assert not result.api.made("POST", "/v2/pods")

    def test_prompts_for_name(self):
        result = _invoke(
            ["create", "--gpu", "4090", "--image", "x"],
            interactive=True,
            input="mine\n",
        )
        assert result.exit_code == 0, result.output
        assert result.api.body("POST", "/v2/pods")["name"] == "mine"


class TestWait:
    def test_create_waits_until_running(self):
        api = FakeApi(
            {
                ("GET", "/v2/pods/pod123"): [
                    {**POD, "status": "PROVISIONING"},
                    {**POD, "status": "STARTING"},
                    {**POD, "runtime": None},
                    {**POD, "runtime": {"uptime": 0}},
                    {**POD, "runtime": {"uptime": 1}},
                ]
            }
        )
        result = _invoke(
            ["create", "a", "--gpu", "4090", "--image", "x", "--wait", "--json"],
            api=api,
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["status"] == "RUNNING"
        assert sum(call[:2] == ("GET", "/v2/pods/pod123") for call in api.calls) == 5

    def test_error_status_fails(self):
        api = FakeApi({("GET", "/v2/pods/pod456"): {**STOPPED, "status": "ERROR"}})
        result = _invoke(["start", "pod456", "--wait"], api=api)
        assert result.exit_code == 1
        assert "pod pod456 is error" in result.output

    def test_timeout(self, monkeypatch):
        monkeypatch.setattr(pod_module, "WAIT_TIMEOUT", -1)
        api = FakeApi({("GET", "/v2/pods/pod456"): STOPPED})
        result = _invoke(["start", "pod456", "--wait"], api=api)
        assert result.exit_code == 1
        assert "still exited" in result.output


class TestUpdate:
    @pytest.mark.parametrize(
        "kind,value,mount",
        [
            ("persistent", "50", {"size": 50, "path": "/workspace"}),
            ("network", "vol1", [{"volumeId": "vol1", "path": "/workspace"}]),
            ("global", "gv1", [{"volumeId": "gv1"}]),
        ],
    )
    def test_null_mounts(self, kind, value, mount):
        api = FakeApi({("GET", "/v2/pods/pod123"): {**POD, "mounts": None}})
        flag = "--persistent-volume" if kind == "persistent" else "--volume"
        result = _invoke(["update", "pod123", flag, value], api=api)
        assert result.exit_code == 0, result.output
        assert api.body("PATCH", "/v2/pods/pod123") == {"mounts": {kind: mount}}

    @pytest.mark.parametrize("option", ["--cmd", "--entrypoint"])
    def test_malformed_command_quoting(self, option):
        result = _invoke(["update", "pod123", option, "python 'unclosed"])
        assert result.exit_code == 2
        assert f"Invalid value for {option}" in result.output
        assert not result.api.made("PATCH", "/v2/pods/pod123")

    def test_nothing_to_update(self):
        result = _invoke(["update", "pod123"])
        assert result.exit_code == 2
        assert "nothing to update" in result.output

    def test_simple_fields_skip_the_read(self):
        result = _invoke(
            shlex.split("""update pod123 --name renamed --lock --no-global-networking
                --image img:2 --registry '' --port 8000/http --disk 80 --cmd ''""")
        )
        assert result.exit_code == 0, result.output
        assert result.api.body("PATCH", "/v2/pods/pod123") == {
            "image": "img:2",
            "cmd": [],
            "disk": 80,
            "ports": ["8000/http"],
            "registry": None,
            "globalNetworking": False,
            "name": "renamed",
            "locked": True,
        }
        assert not result.api.made("GET", "/v2/pods/pod123")
        assert "updated pod pod123" in result.output

    def test_env_edits_existing(self):
        result = _invoke(
            [
                "update",
                "pod123",
                "-e",
                "MODEL=qwen",
                "-e",
                "NEW=1",
                "--unset-env",
                "PRIVATE_SETTING",
                "--unlock",
            ]
        )
        assert result.exit_code == 0, result.output
        assert result.api.body("PATCH", "/v2/pods/pod123") == {
            "locked": False,
            "env": {"MODEL": "qwen", "NEW": "1"},
        }

    def test_mount_path_defaults_to_current(self):
        result = _invoke(["update", "pod123", "--volume", "vol1", "--json"])
        assert result.exit_code == 0, result.output
        assert result.api.body("PATCH", "/v2/pods/pod123") == {
            "mounts": {"network": [{"volumeId": "vol1", "path": "/data"}]}
        }
        assert json.loads(result.stdout)["id"] == "pod123"


@pytest.mark.parametrize("command", ["create", "update"])
def test_volume_lookup_failure_prevents_pod_mutation(command):
    api = FakeApi(
        {
            ("GET", "/v2/network-volumes/missing"): error.QueryError(
                "not found", status_code=404
            ),
            ("GET", "/v2/global-volumes/missing"): error.QueryError(
                "not found", status_code=404
            ),
        }
    )
    args = (
        ["create", "a", "--gpu", "4090", "--image", "x"]
        if command == "create"
        else ["update", "pod123"]
    )
    result = _invoke([*args, "--volume", "missing"], api=api)
    assert result.exit_code == 1
    assert "not found" in result.output
    assert all(method == "GET" for method, *_ in api.calls)


def test_global_only_pod_mount_does_not_pin_data_center():
    _, body = _create(["a", "--gpu", "4090", "--image", "x", "--volume", "gv1"])
    assert body["mounts"] == {"global": [{"volumeId": "gv1"}]}
    assert "dataCenterIds" not in body


def test_repeated_pod_mount_preserves_each_existing_path():
    api = FakeApi(
        {
            ("GET", "/v2/pods/pod123"): {
                **POD,
                "mounts": {
                    "network": [{"volumeId": "vol1", "path": "/models"}],
                    "global": [{"volumeId": "gv1", "path": "/shared"}],
                },
            },
        }
    )
    result = _invoke(
        ["update", "pod123", "--volume", "vol1", "--volume", "gv1"], api=api
    )
    assert result.exit_code == 0, result.output
    assert api.body("PATCH", "/v2/pods/pod123") == {
        "mounts": {
            "network": [{"volumeId": "vol1", "path": "/models"}],
            "global": [{"volumeId": "gv1", "path": "/shared"}],
        }
    }


def test_duplicate_pod_volume_is_rejected():
    result = _invoke(
        [
            "create",
            "a",
            "--gpu",
            "4090",
            "--image",
            "x",
            "--volume",
            "vol1",
            "--volume",
            "vol1",
        ]
    )
    assert result.exit_code == 2
    assert "specified more than once" in result.output
    assert not result.api.made("POST", "/v2/pods")


@pytest.mark.parametrize("command", ["create", "update"])
@pytest.mark.parametrize(
    "paths", [("", ""), (":/models", ":/models/"), (":/models", ":/data/../models")]
)
def test_pod_duplicate_mount_paths_are_rejected(command, paths):
    api = FakeApi(
        {
            ("GET", "/v2/network-volumes/vol2"): {
                "id": "vol2",
                "dataCenter": "EU-RO-1",
            },
            ("GET", "/v2/pods/pod123"): {**POD, "mounts": {}},
        }
    )
    args = (
        ["create", "a", "--gpu", "4090", "--image", "x"]
        if command == "create"
        else ["update", "pod123"]
    )
    result = _invoke(
        args + ["--volume", "vol1" + paths[0], "--volume", "vol2" + paths[1]], api=api
    )
    assert result.exit_code == 2, result.output
    assert "multiple volumes target" in result.output
    assert not any(call[0] in ("POST", "PATCH") for call in api.calls)


def test_distinct_pod_network_mount_paths_are_accepted():
    api = FakeApi(
        {("GET", "/v2/network-volumes/vol2"): {"id": "vol2", "dataCenter": "EU-RO-1"}}
    )
    result = _invoke(
        [
            "create",
            "a",
            "--gpu",
            "4090",
            "--image",
            "x",
            "--volume",
            "vol1:/models",
            "--volume",
            "vol2:/data",
        ],
        api=api,
    )
    assert result.exit_code == 0, result.output
    assert api.body("POST", "/v2/pods")["mounts"]["network"] == [
        {"volumeId": "vol1", "path": "/models"},
        {"volumeId": "vol2", "path": "/data"},
    ]


def test_duplicate_mount_paths_across_storage_types_are_rejected():
    result = _invoke(
        [
            "create",
            "a",
            "--gpu",
            "4090",
            "--image",
            "x",
            "--volume",
            "vol1",
            "--volume",
            "gv1:/workspace",
        ]
    )
    assert result.exit_code == 2
    assert "multiple volumes target" in result.output
    assert not result.api.made("POST", "/v2/pods")


def test_pod_network_volumes_require_one_data_center():
    api = FakeApi(
        {
            ("GET", "/v2/network-volumes/vol2"): {
                "id": "vol2",
                "dataCenter": "US-TX-3",
            },
        }
    )
    result = _invoke(
        [
            "create",
            "a",
            "--gpu",
            "4090",
            "--image",
            "x",
            "--volume",
            "vol1:/a",
            "--volume",
            "vol2:/b",
        ],
        api=api,
    )
    assert result.exit_code == 2
    assert "must share a data center" in result.output
    assert not api.made("POST", "/v2/pods")


@pytest.mark.parametrize(
    "placement",
    [
        ["--region", "eu", "--region", "na"],
        ["--data-center", "EU-RO-1", "--data-center", "US-TX-3"],
    ],
)
def test_explicit_placement_rejects_volumes_in_different_centers(placement):
    api = FakeApi(
        {("GET", "/v2/network-volumes/vol2"): {"id": "vol2", "dataCenter": "US-TX-3"}}
    )
    result = _invoke(
        [
            "create",
            "a",
            "--gpu",
            "4090",
            "--image",
            "x",
            "--volume",
            "vol1:/models",
            "--volume",
            "vol2:/data",
            *placement,
        ],
        api=api,
    )
    assert result.exit_code == 2, result.output
    assert "must share a data center" in result.output
    assert not api.made("POST", "/v2/pods")


@pytest.mark.parametrize(
    "placement", [["--region", "na"], ["--data-center", "US-TX-3"]]
)
def test_network_volume_must_fit_explicit_placement(placement):
    result = _invoke(
        ["create", "a", "--gpu", "4090", "--image", "x", "--volume", "vol1", *placement]
    )
    assert result.exit_code == 2, result.output
    assert "EU-RO-1, outside the requested placement" in result.output
    assert not result.api.made("POST", "/v2/pods")


@pytest.mark.parametrize(
    "placement,expected",
    [
        ([], ["EU-RO-1"]),
        (["--region", "eu"], ["EU-RO-1", "EU-CZ-1"]),
        (
            ["--data-center", "US-TX-3", "--data-center", "EU-RO-1"],
            ["US-TX-3", "EU-RO-1"],
        ),
    ],
)
def test_network_placement_uses_resolved_centers_without_refetching(
    placement, expected
):
    api = FakeApi(
        {("GET", "/v2/network-volumes/vol2"): {"id": "vol2", "dataCenter": "EU-RO-1"}}
    )
    result, body = _create(
        [
            "a",
            "--gpu",
            "h100",
            "--image",
            "x",
            "--volume",
            "vol1:/models",
            "--volume",
            "vol2:/data",
            *placement,
        ],
        api=api,
    )
    assert body["dataCenterIds"] == expected
    assert [call[1] for call in api.calls if "volumes/" in call[1]] == [
        "/v2/network-volumes/vol1",
        "/v2/network-volumes/vol2",
    ]


@pytest.mark.parametrize(
    "existing,volume",
    [
        ({"network": [{"volumeId": "vol1", "path": "/shared"}]}, "vol2:/shared/"),
        ({"global": [{"volumeId": "gv1", "path": "/shared"}]}, "vol2:/shared"),
        ({"network": [{"volumeId": "vol1", "path": "/shared"}]}, "gv1:/shared"),
        ({"persistent": {"size": 50, "path": "/shared"}}, "vol2:/shared"),
    ],
)
def test_update_rejects_paths_colliding_with_retained_mounts(existing, volume):
    api = FakeApi(
        {
            ("GET", "/v2/pods/pod123"): {**POD, "mounts": existing},
            ("GET", "/v2/network-volumes/vol2"): {
                "id": "vol2",
                "dataCenter": "EU-RO-1",
            },
        }
    )
    result = _invoke(["update", "pod123", "--volume", volume], api=api)
    assert result.exit_code == 2, result.output
    assert "multiple volumes target '/shared'" in result.output
    assert not api.made("PATCH", "/v2/pods/pod123")


def test_update_validates_retained_mounts_without_sending_them():
    current = {
        **POD,
        "mounts": {
            "network": [{"volumeId": "vol1", "path": "/data"}],
            "global": [{"volumeId": "gv1", "path": "/shared"}],
        },
    }
    api = FakeApi(
        {
            ("GET", "/v2/pods/pod123"): current,
            ("GET", "/v2/network-volumes/vol2"): {
                "id": "vol2",
                "dataCenter": "EU-RO-1",
            },
        }
    )
    result = _invoke(["update", "pod123", "--volume", "vol2:/models"], api=api)
    assert result.exit_code == 0, result.output
    assert api.body("PATCH", "/v2/pods/pod123") == {
        "mounts": {"network": [{"volumeId": "vol2", "path": "/models"}]},
    }
    assert current["mounts"] == {
        "network": [{"volumeId": "vol1", "path": "/data"}],
        "global": [{"volumeId": "gv1", "path": "/shared"}],
    }


def test_update_can_swap_paths_of_two_existing_volumes():
    api = FakeApi(
        {
            ("GET", "/v2/pods/pod123"): {
                **POD,
                "mounts": {
                    "network": [
                        {"volumeId": "vol1", "path": "/models"},
                        {"volumeId": "vol2", "path": "/data"},
                    ],
                    "persistent": None,
                    "global": None,
                },
            },
            ("GET", "/v2/network-volumes/vol2"): {
                "id": "vol2",
                "dataCenter": "EU-RO-1",
            },
        }
    )
    result = _invoke(
        ["update", "pod123", "--volume", "vol1:/data", "--volume", "vol2:/models"],
        api=api,
    )
    assert result.exit_code == 0, result.output
    assert api.body("PATCH", "/v2/pods/pod123") == {
        "mounts": {
            "network": [
                {"volumeId": "vol1", "path": "/data"},
                {"volumeId": "vol2", "path": "/models"},
            ]
        }
    }


@pytest.mark.parametrize("pod_center", ["EU-RO-1", None])
def test_update_rejects_network_volumes_in_different_centers(pod_center):
    api = FakeApi(
        {
            ("GET", "/v2/pods/pod123"): {**POD, "dataCenterId": pod_center},
            ("GET", "/v2/network-volumes/vol2"): {
                "id": "vol2",
                "dataCenter": "US-TX-3",
            },
        }
    )
    result = _invoke(
        ["update", "pod123", "--volume", "vol1:/a", "--volume", "vol2:/b"], api=api
    )
    assert result.exit_code == 2, result.output
    assert "must share a data center" in result.output
    assert not api.made("PATCH", "/v2/pods/pod123")


@pytest.mark.parametrize("existing_mounts", [None, POD["mounts"]])
def test_update_rejects_network_volume_outside_pod_center(existing_mounts):
    api = FakeApi(
        {
            ("GET", "/v2/pods/pod123"): {**POD, "mounts": existing_mounts},
            ("GET", "/v2/network-volumes/vol2"): {
                "id": "vol2",
                "dataCenter": "US-TX-3",
            },
        }
    )
    result = _invoke(["update", "pod123", "--volume", "vol2:/models"], api=api)
    assert result.exit_code == 2, result.output
    assert "US-TX-3, outside the requested placement" in result.output
    assert not api.made("PATCH", "/v2/pods/pod123")


@pytest.mark.parametrize("pod_center", ["EU-RO-1", None])
def test_update_accepts_compatible_network_volumes_without_refetching(pod_center):
    api = FakeApi(
        {
            ("GET", "/v2/pods/pod123"): {**POD, "dataCenterId": pod_center},
            ("GET", "/v2/network-volumes/vol2"): {
                "id": "vol2",
                "dataCenter": "EU-RO-1",
            },
        }
    )
    result = _invoke(
        ["update", "pod123", "--volume", "vol1:/a", "--volume", "vol2:/b"], api=api
    )
    assert result.exit_code == 0, result.output
    assert api.body("PATCH", "/v2/pods/pod123") == {
        "mounts": {
            "network": [
                {"volumeId": "vol1", "path": "/a"},
                {"volumeId": "vol2", "path": "/b"},
            ]
        }
    }
    assert [call[1] for call in api.calls if "volumes/" in call[1]] == [
        "/v2/network-volumes/vol1",
        "/v2/network-volumes/vol2",
    ]


@pytest.mark.parametrize("command", ["create", "update"])
@pytest.mark.parametrize("second_path", ["//shared", "//data/../shared", "///shared"])
def test_leading_slashes_cannot_bypass_mount_collision_checks(command, second_path):
    api = FakeApi(
        {
            ("GET", "/v2/network-volumes/vol2"): {
                "id": "vol2",
                "dataCenter": "EU-RO-1",
            },
        }
    )
    args = (
        ["create", "a", "--gpu", "4090", "--image", "x"]
        if command == "create"
        else ["update", "pod123"]
    )
    result = _invoke(
        [*args, "--volume", "vol1:/shared", "--volume", f"vol2:{second_path}"], api=api
    )
    assert result.exit_code == 2, result.output
    assert "multiple volumes target '/shared'" in result.output
    assert not any(call[0] in ("POST", "PATCH") for call in api.calls)


@pytest.mark.parametrize(
    "existing_path,new_path", [("/shared", "//shared"), ("//shared", "/shared")]
)
def test_leading_slash_collision_checks_include_retained_mounts(
    existing_path, new_path
):
    api = FakeApi(
        {
            ("GET", "/v2/pods/pod123"): {
                **POD,
                "mounts": {
                    "global": [{"volumeId": "gv1", "path": existing_path}],
                },
            },
        }
    )
    result = _invoke(["update", "pod123", "--volume", f"vol1:{new_path}"], api=api)
    assert result.exit_code == 2, result.output
    assert "multiple volumes target '/shared'" in result.output
    assert not api.made("PATCH", "/v2/pods/pod123")


def test_noncolliding_double_slash_mount_path_is_preserved():
    result = _invoke(["update", "pod123", "--volume", "gv1://shared"])
    assert result.exit_code == 0, result.output
    assert result.api.body("PATCH", "/v2/pods/pod123") == {
        "mounts": {"global": [{"volumeId": "gv1", "path": "//shared"}]},
    }


class TestActions:
    @pytest.mark.parametrize("action", ["stop", "restart"])
    def test_action(self, action):
        result = _invoke([action, "pod123"])
        assert result.exit_code == 0, result.output
        assert result.api.body("POST", "/v2/pods/pod123/action") == {"action": action}

    def test_start_wait(self):
        api = FakeApi(
            {
                ("GET", "/v2/pods/pod456"): [
                    {**STOPPED, "status": "STARTING"},
                    {**STOPPED, "status": "RUNNING", "runtime": {"uptime": 46}},
                    {**STOPPED, "status": "RUNNING", "runtime": {"uptime": 1}},
                ]
            }
        )
        result = _invoke(["start", "pod456", "--wait", "--json"], api=api)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["runtime"] == {"uptime": 1}
        assert "started pod pod456" in result.stderr

    def test_restart_wait_rejects_recent_pre_action_runtime(self):
        previous = {**POD, "runtime": {"uptime": 1}}
        restarted = {**previous, "startedAt": "2026-10-19T20:02:00Z"}
        api = FakeApi(
            {
                ("GET", "/v2/pods/pod123"): [
                    previous,
                    previous,
                    {**previous, "runtime": None},
                    restarted,
                ]
            }
        )
        result = _invoke(["restart", "pod123", "--wait", "--json"], api=api)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == restarted
        assert [call[:2] for call in api.calls] == [
            ("GET", "/v2/pods/pod123"),
            ("POST", "/v2/pods/pod123/action"),
            ("GET", "/v2/pods/pod123"),
            ("GET", "/v2/pods/pod123"),
            ("GET", "/v2/pods/pod123"),
        ]

    @pytest.mark.parametrize("started_at", [None, POD["startedAt"]])
    def test_restart_wait_requires_new_start_timestamp(self, monkeypatch, started_at):
        monkeypatch.setattr(pod_module, "WAIT_TIMEOUT", -1)
        stale = {**POD, "runtime": {"uptime": 1}, "startedAt": started_at}
        api = FakeApi({("GET", "/v2/pods/pod123"): stale})
        result = _invoke(["restart", "pod123", "--wait"], api=api)
        assert result.exit_code == 1
        assert "still running" in result.output

    def test_restart_wait_rejects_stale_runtime_with_new_timestamp(self):
        restarted = {**POD, "startedAt": "2026-10-19T20:02:00Z"}
        ready = {**restarted, "runtime": {"uptime": 1}}
        api = FakeApi({("GET", "/v2/pods/pod123"): [POD, restarted, ready]})
        result = _invoke(["restart", "pod123", "--wait", "--json"], api=api)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == ready
        assert sum(call[:2] == ("GET", "/v2/pods/pod123") for call in api.calls) == 3

    def test_restart_wait_rejects_recent_runtime_with_new_timestamp(self, monkeypatch):
        monkeypatch.setattr(pod_module, "WAIT_TIMEOUT", -1)
        previous = {**POD, "runtime": {"uptime": 1}}
        restarted = {**previous, "startedAt": "2026-10-19T20:02:00Z"}
        api = FakeApi({("GET", "/v2/pods/pod123"): [previous, restarted]})
        result = _invoke(["restart", "pod123", "--wait"], api=api)
        assert result.exit_code == 1
        assert "still running" in result.output

    def test_picker_offers_pods_that_allow_the_action(self):
        with patch("InquirerPy.inquirer.fuzzy") as fuzzy:
            fuzzy.return_value.execute.return_value = "pod456"
            result = _invoke(["start"], interactive=True)
        assert result.exit_code == 0, result.output
        assert [c.value for c in fuzzy.call_args.kwargs["choices"]] == ["pod456"]

    def test_api_error(self):
        api = FakeApi(
            {
                ("POST", "/v2/pods/pod123/action"): error.QueryError(
                    "pod is locked", "POST"
                )
            }
        )
        result = _invoke(["stop", "pod123"], api=api)
        assert result.exit_code == 1
        assert "pod is locked" in result.output


class TestTerminate:
    @pytest.mark.parametrize("command", ["terminate", "delete"])
    @pytest.mark.parametrize("answer", ["y", "n"])
    def test_confirmation_identifies_pod(self, command, answer):
        result = _invoke([command, "pod123"], interactive=True, input=f"{answer}\n")
        assert result.exit_code == (0 if answer == "y" else 1), result.output
        assert "terminate pod pod123 (trainer)?" in result.output
        assert "its disk and persistent volume are deleted" in result.output
        assert [call[:2] for call in result.api.calls] == [
            ("GET", "/v2/pods/pod123"),
            *([("DELETE", "/v2/pods/pod123")] if answer == "y" else []),
        ]

    def test_yes_skips_name_lookup(self):
        result = _invoke(["terminate", "pod123", "--yes"])
        assert result.exit_code == 0, result.output
        assert [call[:2] for call in result.api.calls] == [
            ("DELETE", "/v2/pods/pod123")
        ]

    def test_lookup_failure_prevents_deletion(self):
        api = FakeApi(
            {("GET", "/v2/pods/pod123"): error.QueryError("pod not found", "GET")}
        )
        result = _invoke(
            ["terminate", "pod123"], api=api, interactive=True, input="y\n"
        )
        assert result.exit_code == 1
        assert "Error: pod not found" in result.output
        assert not api.made("DELETE", "/v2/pods/pod123")

    @pytest.mark.parametrize("command", ["terminate", "delete"])
    def test_with_yes(self, command):
        result = _invoke([command, "pod123", "--yes"])
        assert result.exit_code == 0, result.output
        assert result.api.made("DELETE", "/v2/pods/pod123")
        assert "terminated pod pod123" in result.output

    def test_needs_confirmation(self):
        result = _invoke(["terminate", "pod123"])
        assert result.exit_code == 2
        assert "--yes" in result.output
        assert not result.api.made("DELETE", "/v2/pods/pod123")

    def test_interactive_confirm(self):
        result = _invoke(["terminate", "pod123"], interactive=True, input="n\n")
        assert result.exit_code == 1
        assert not result.api.made("DELETE", "/v2/pods/pod123")


class TestConnect:
    def test_launches_terminal(self):
        ssh = MagicMock()
        with patch(
            "runpod.cli.utils.ssh_cmd.SSHConnection", return_value=ssh
        ) as connection:
            result = _invoke(["connect", "pod123"])
        assert result.exit_code == 0, result.output
        connection.assert_called_once_with("pod123")
        ssh.launch_terminal.assert_called_once()

    def test_failure_is_clean(self):
        with patch(
            "runpod.cli.utils.ssh_cmd.SSHConnection", side_effect=TimeoutError("no ssh")
        ):
            result = _invoke(["connect", "pod123"])
        assert result.exit_code == 1
        assert "Error: no ssh" in result.output

    def test_sync_is_mounted(self):
        result = _invoke(["sync", "--help"])
        assert result.exit_code == 0


@pytest.mark.parametrize(
    "args, expected",
    [
        ([], dict(follow=False, tail=100, source=None, since=None, as_json=False)),
        (
            [
                "--follow",
                "--tail",
                "5",
                "--source",
                "container",
                "--since",
                "2026-10-19T00:00:00Z",
                "--json",
            ],
            dict(
                follow=True,
                tail=5,
                source="container",
                since="2026-10-19T00:00:00Z",
                as_json=True,
            ),
        ),
    ],
)
def test_logs_forward_options(args, expected):
    with patch("runpod.rp_cli.logs.show_logs") as show_logs:
        result = _invoke(["logs", "pod123", *args])
    assert result.exit_code == 0, result.output
    show_logs.assert_called_once_with("pod123", **expected)


def test_logs_reject_tail_above_api_limit():
    with patch("runpod.rp_cli.logs.show_logs") as show_logs:
        result = _invoke(["logs", "pod123", "--tail", "5001"])
    assert result.exit_code == 2
    assert "5000" in result.output
    show_logs.assert_not_called()


class TestCompletion:
    def test_completers(self):
        api = FakeApi()
        with (
            patch("runpod.rp_cli.pod.run_rest_request", api),
            patch("runpod.api.rest.run_rest_request", api),
            patch("runpod.rp_cli.compute.list_datacenters", return_value=DATACENTERS),
        ):
            pods = pod_module._complete_pods(None, None, "pod1")
            datacenters = pod_module._complete_datacenters(None, None, "EU")
            volumes = pod_module._complete_volumes(None, None, "")
            registries = pod_module._complete_registries(None, None, "g")
        assert [(item.value, item.help) for item in pods] == [
            ("pod123", "trainer  running")
        ]
        assert [item.value for item in datacenters] == ["EU-RO-1", "EU-CZ-1"]
        assert [(item.value, item.help) for item in volumes] == [
            ("vol1", "network  data"),
            ("gv1", "global  shared"),
        ]
        assert [item.value for item in registries] == ["ghcr"]


def test_sync_checks_account_keys_over_rest_only():
    source, destination = MagicMock(), MagicMock()
    source.__enter__.return_value = source
    destination.__enter__.return_value = destination
    source.ssh.exec_command.side_effect = [
        (None, BytesIO(value), None) for value in (b"1", b"exists", b"created", b"1K")
    ]
    destination.ssh.exec_command.return_value = (None, BytesIO(b"1"), None)
    with (
        patch(
            "runpod.cli.groups.ssh.functions.run_rest_request",
            return_value={"keys": ["ssh-ed25519 dGVzdC1rZXk= test-fixture"]},
        ) as rest,
        patch(
            "runpod.api.ctl_commands.run_graphql_query",
            side_effect=AssertionError("GraphQL forbidden"),
        ) as graphql,
        patch(
            "runpod.cli.utils.ssh_cmd.SSHConnection",
            side_effect=[source, destination],
        ),
    ):
        result = _invoke(["sync", "source-pod", "destination-pod"])
    assert result.exit_code == 0, result.output
    assert "Found 1 SSH key(s)" in result.output
    assert "Sync completed successfully" in result.output
    rest.assert_called_once_with("GET", "/v2/account/ssh-keys")
    graphql.assert_not_called()
    source.get_file.assert_called_once()
    destination.put_file.assert_called_once()


def test_get_urls_honor_proxy_domain_override(monkeypatch):
    monkeypatch.setenv("RUNPOD_PROXY_DOMAIN", "proxy.example.test")
    result = _invoke(["get", "pod123"])
    assert result.exit_code == 0, result.output
    urls = [token for token in result.output.split() if token.startswith("https://")]
    assert urls == ["https://pod123-8888.proxy.example.test"]
