"""project dependencies used by app builds."""

import json
from unittest.mock import patch

import pytest

from runpod.apps import App, Queue
from runpod.apps.app import _clear_registry
from runpod.apps.build import (
    BuildError,
    _pyproject_requirements,
    build_environment,
    collect_requirements,
)


@pytest.fixture(autouse=True)
def clean_registry():
    _clear_registry()
    yield
    _clear_registry()


def write_dependencies(root, dependencies):
    (root / "pyproject.toml").write_text(
        '[project]\nname = "distribution-name"\nversion = "0.1.0"\n'
        f"dependencies = {json.dumps(dependencies)}\n"
    )


def test_project_dependencies_reach_vendor_without_matching_app_name(tmp_path):
    write_dependencies(tmp_path, ["pyfiglet==1.0.2"])
    app = App("app-name")

    @app.queue(name="fig", cpu="cpu3c-1-2")
    def fig():
        pass

    assert collect_requirements(tmp_path, app) == ["pyfiglet==1.0.2"]
    with (
        patch("runpod.apps.build.vendor") as vendor,
        patch("runpod.apps.build.sync_running_package"),
    ):
        result = build_environment(app, tmp_path, scratch_dir=tmp_path / "scratch")

    assert "pyfiglet==1.0.2" in result.requirements
    assert "pyfiglet==1.0.2" in vendor.call_args.args[1]


def test_merges_all_sources_and_preserves_pep508_requirements(tmp_path):
    requirements = [
        "numpy==1.26.4",
        'requests[socks]>=2; python_version >= "3.10"',
        "models @ https://example.com/models.whl",
    ]
    write_dependencies(tmp_path, requirements)
    (tmp_path / "requirements.txt").write_text("numpy==1.26.4\npandas\n")
    app = App("app-name")

    @app.queue(name="q", cpu="cpu3c-1-2", dependencies=["numpy", "numpy<2", "pandas"])
    def q():
        pass

    assert collect_requirements(tmp_path, app) == [
        "numpy==1.26.4",
        "pandas",
        *requirements[1:],
        "numpy<2",
    ]


@pytest.mark.parametrize(
    "contents",
    [
        "",
        "[tool.black]\nline-length = 88\n",
        '[project]\nname = "distribution-name"\n',
        "[project]\ndependencies = []\n",
        """[project.optional-dependencies]
dev = ["pytest"]
[dependency-groups]
test = ["pytest-cov"]
[build-system]
requires = ["setuptools"]
""",
    ],
)
def test_missing_runtime_dependencies_are_empty(tmp_path, contents):
    (tmp_path / "pyproject.toml").write_text(contents)
    assert collect_requirements(tmp_path, App("app-name")) == []


def test_reads_only_selected_project_root(tmp_path, monkeypatch):
    selected = tmp_path / "selected"
    selected.mkdir()
    write_dependencies(tmp_path, ["unrelated-parent"])
    write_dependencies(selected, ["pyfiglet==1.0.2"])
    nested = selected / "nested"
    nested.mkdir()
    write_dependencies(nested, ["unrelated-child"])
    monkeypatch.chdir(tmp_path)

    assert collect_requirements(selected, App("app-name")) == ["pyfiglet==1.0.2"]


@pytest.mark.parametrize("dynamic", ["dependencies", "version"])
@pytest.mark.parametrize("mixed", [False, True])
def test_dynamic_dependencies_warn_once_per_build(tmp_path, caplog, dynamic, mixed):
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "distribution-name"\ndynamic = ["{dynamic}"]\n'
    )
    (tmp_path / "requirements.txt").write_text("pyfiglet==1.0.2\n")
    app = App("app-name")

    @app.queue(name="cpu", cpu="cpu3c-1-2")
    def cpu():
        pass

    if mixed:

        @app.queue(name="gpu", gpu="AMPERE_16")
        def gpu():
            pass

    with (
        patch("runpod.apps.build.vendor"),
        patch("runpod.apps.build.sync_running_package"),
    ):
        result = build_environment(app, tmp_path, scratch_dir=tmp_path / "scratch")

    assert "pyfiglet==1.0.2" in result.requirements
    warnings = [record.message for record in caplog.records]
    if dynamic == "dependencies":
        assert len(warnings) == 1
        assert str(tmp_path / "pyproject.toml") in warnings[0]
        assert "build-backend dynamic dependencies are not evaluated" in warnings[0]
        assert "static [project].dependencies or supply requirements.txt" in warnings[0]
    else:
        assert warnings == []


@pytest.mark.parametrize(
    "contents",
    [
        "[project\n",
        'project = "not-a-table"\n',
        '[project]\ndependencies = "pyfiglet"\n',
        '[project.dependencies]\npyfiglet = "1.0.2"\n',
        "[project]\ndependencies = [42]\n",
        '[project]\ndependencies = ["--index-url=https://example.com"]\n',
        """[project]
dependencies = ["acme-utils"]
[tool]
uv = "not-a-table"
""",
    ],
)
def test_invalid_project_dependencies_fail_before_vendoring(tmp_path, contents):
    (tmp_path / "pyproject.toml").write_text(contents)
    with patch("runpod.apps.build.vendor") as vendor:
        with pytest.raises(BuildError, match="pyproject.toml"):
            build_environment(
                App("app-name"), tmp_path, scratch_dir=tmp_path / "scratch"
            )
    vendor.assert_not_called()


@pytest.mark.parametrize("other_source", ["requirements.txt", "resource 'q'"])
def test_conflicts_report_pyproject_and_other_source(tmp_path, other_source):
    write_dependencies(tmp_path, ["numpy==1.26.4"])
    app = App("app-name")
    if other_source == "requirements.txt":
        (tmp_path / "requirements.txt").write_text("numpy==2.1.3\n")
    else:

        @app.queue(name="q", cpu="cpu3c-1-2", dependencies=["numpy>=2"])
        def q():
            pass

    with patch("runpod.apps.build.vendor") as vendor:
        with pytest.raises(BuildError, match="conflicting dependency") as exc:
            build_environment(app, tmp_path, scratch_dir=tmp_path / "scratch")
    vendor.assert_not_called()
    assert "pyproject.toml [project].dependencies" in str(exc.value)
    assert other_source in str(exc.value)


@pytest.mark.parametrize("sdk", ["runpod>=2.4.0", "RunPod[all]==2.4.0"])
@pytest.mark.parametrize("package_spec", [None, "runpod==2.5.0"])
def test_uv_project_uses_worker_sdk_without_vendoring_project_runpod(
    tmp_path, monkeypatch, caplog, sdk, package_spec
):
    write_dependencies(tmp_path, [sdk, "pyfiglet==1.0.2", "runpod-helper"])
    if package_spec:
        monkeypatch.setenv("RUNPOD_PACKAGE_SPEC", package_spec)
    else:
        monkeypatch.delenv("RUNPOD_PACKAGE_SPEC", raising=False)
    caplog.set_level("DEBUG", logger="runpod.apps.build")
    app = App("app-name")

    @app.queue(name="fig", cpu="cpu3c-1-2")
    def fig():
        pass

    assert collect_requirements(tmp_path, app) == ["pyfiglet==1.0.2", "runpod-helper"]
    with patch("runpod.apps.build.vendor") as vendor:
        result = build_environment(app, tmp_path, scratch_dir=tmp_path / "scratch")

    assert sdk not in result.requirements
    assert "pyfiglet==1.0.2" in vendor.call_args.args[1]
    assert "omitting runpod from project dependencies" in caplog.text
    if package_spec:
        assert vendor.call_args_list[0].args[1] == [package_spec]
        assert vendor.call_args_list[0].kwargs["no_deps"] is True
    else:
        assert (result.env_dir / "runpod/apps/__init__.py").is_file()


@pytest.mark.parametrize(
    "override",
    [
        "{ workspace = true }",
        '{ path = "../acme-utils" }',
        '{ git = "https://example.com/acme-utils.git" }',
        '{ url = "https://example.com/acme_utils.whl" }',
        '{ index = "internal" }',
        '[{ index = "internal", marker = "sys_platform == \'linux\'" }]',
    ],
)
def test_uv_source_overrides_fail_before_vendoring_even_when_excluded(
    tmp_path, override
):
    write_dependencies(tmp_path, ["acme-utils>=1"])
    with (tmp_path / "pyproject.toml").open("a") as config:
        config.write(f"[tool.uv.sources]\nAcme_Utils = {override}\n")
    with patch("runpod.apps.build.vendor") as vendor:
        with pytest.raises(
            BuildError, match=r"acme-utils.*\[tool.uv.sources\].Acme_Utils"
        ):
            build_environment(
                App("app-name"),
                tmp_path,
                exclude=["acme-utils"],
                scratch_dir=tmp_path / "scratch",
            )
    vendor.assert_not_called()


@pytest.mark.parametrize(
    "override",
    [
        '{ source = "internal" }',
        '{ path = "../acme-utils" }',
        '{ git = "https://example.com/acme-utils.git" }',
        '{ url = "https://example.com/acme_utils.whl" }',
        '[{ source = "internal", python = ">=3.10" }]',
    ],
)
def test_poetry_dependency_source_enrichment_is_rejected(tmp_path, override):
    write_dependencies(tmp_path, ["acme-utils>=1"])
    with (tmp_path / "pyproject.toml").open("a") as config:
        config.write(f"[tool.poetry.dependencies]\nAcme_Utils = {override}\n")
    with pytest.raises(BuildError, match=r"acme-utils.*\[tool.poetry.dependencies\]"):
        collect_requirements(tmp_path, App("app-name"))


@pytest.mark.parametrize(
    "settings",
    [
        '[[tool.uv.index]]\nurl = "https://example.com/simple"\n',
        '[[tool.uv.index]]\nurl = "https://example.com/simple"\ndefault = true\n',
        """[[tool.uv.index]]
url = "https://example.com/simple"
default = true
explicit = true
""",
        '[tool.uv]\nindex-url = "https://example.com/simple"\n',
        '[tool.uv]\nextra-index-url = ["https://example.com/simple"]\n',
        "[tool.uv]\nno-index = true\n",
        '[[tool.poetry.source]]\nname = "internal"\n',
        '[[tool.poetry.source]]\nname = "internal"\npriority = "primary"\n',
        '[[tool.poetry.source]]\nname = "internal"\npriority = "supplemental"\n',
    ],
)
def test_global_index_overrides_cannot_fall_back_to_public_pypi(tmp_path, settings):
    write_dependencies(tmp_path, ["acme-utils>=1"])
    with (tmp_path / "pyproject.toml").open("a") as config:
        config.write(settings)
    with patch("runpod.apps.build.vendor") as vendor:
        with pytest.raises(BuildError, match="acme-utils.*tool.*direct reference"):
            build_environment(
                App("app-name"), tmp_path, scratch_dir=tmp_path / "scratch"
            )
    vendor.assert_not_called()


@pytest.mark.parametrize(
    "settings",
    [
        '[[tool.uv.index]]\nurl = "https://example.com/simple"\nexplicit = true\n',
        '[[tool.poetry.source]]\nname = "internal"\npriority = "explicit"\n',
        '[[tool.poetry.source]]\nname = "PyPI"\npriority = "primary"\n',
        "[tool.uv.sources]\nother = { workspace = true }\n",
        '[tool.poetry.dependencies]\nacme-utils = { version = ">=1" }\n',
    ],
)
def test_unrelated_or_public_source_configuration_allows_project_requirement(
    tmp_path, settings
):
    write_dependencies(tmp_path, ["acme-utils>=1"])
    with (tmp_path / "pyproject.toml").open("a") as config:
        config.write(settings)
    assert collect_requirements(tmp_path, App("app-name")) == ["acme-utils>=1"]


def test_direct_reference_independent_of_custom_index_is_preserved(tmp_path):
    requirement = "acme-utils @ https://example.com/acme_utils.whl"
    write_dependencies(tmp_path, [requirement])
    with (tmp_path / "pyproject.toml").open("a") as config:
        config.write('[[tool.uv.index]]\nurl = "https://example.com/simple"\n')
    assert collect_requirements(tmp_path, App("app-name")) == [requirement]


def test_direct_reference_with_its_own_source_override_is_rejected(tmp_path):
    write_dependencies(tmp_path, ["acme-utils @ https://example.com/acme_utils.whl"])
    with (tmp_path / "pyproject.toml").open("a") as config:
        config.write("[tool.uv.sources]\nacme-utils = { workspace = true }\n")
    with pytest.raises(BuildError, match=r"acme-utils.*\[tool.uv.sources\]"):
        collect_requirements(tmp_path, App("app-name"))


@pytest.mark.parametrize("dependency", ["torch", "peft"])
def test_project_dependencies_apply_to_cpu_workers_in_mixed_app(tmp_path, dependency):
    write_dependencies(tmp_path, [dependency])
    app = App("app-name")

    @app.queue(name="gpu", gpu="AMPERE_16")
    def gpu():
        pass

    @app.queue(name="cpu", cpu="cpu3c-1-2")
    def cpu():
        pass

    def vendor(env_dir, requirements, *args, **kwargs):
        if "peft" in requirements:
            for name, requires in [("peft", "Requires-Dist: torch\n"), ("torch", "")]:
                metadata = env_dir / f"{name}-1.0.dist-info"
                metadata.mkdir()
                (metadata / "METADATA").write_text(
                    f"Name: {name}\nVersion: 1.0\n{requires}"
                )

    with (
        patch("runpod.apps.build.vendor", side_effect=vendor),
        patch("runpod.apps.build.sync_running_package"),
    ):
        result = build_environment(app, tmp_path, scratch_dir=tmp_path / "scratch")

    assert result.excluded == ["torch"]


@pytest.mark.parametrize(
    "dynamic",
    ["5", "true", '"dependencies"', "{ dependencies = true }", "[5]", '["version", 5]'],
)
def test_invalid_dynamic_metadata_fails_before_vendoring(tmp_path, dynamic):
    config = tmp_path / "pyproject.toml"
    config.write_text(f"[project]\ndynamic = {dynamic}\n")

    with patch("runpod.apps.build.vendor") as vendor:
        with pytest.raises(BuildError) as exc:
            build_environment(
                App("app-name"), tmp_path, scratch_dir=tmp_path / "scratch"
            )

    assert str(exc.value) == f"{config}: [project].dynamic must be an array of strings"
    vendor.assert_not_called()


@pytest.mark.parametrize("dynamic", ["5", '["dependencies", 5]'])
def test_dynamic_metadata_is_validated_when_warnings_are_disabled(tmp_path, dynamic):
    (tmp_path / "pyproject.toml").write_text(f"[project]\ndynamic = {dynamic}\n")

    with pytest.raises(
        BuildError, match=r"\[project\].dynamic must be an array of strings"
    ):
        _pyproject_requirements(tmp_path, warn_dynamic=False)


@pytest.mark.parametrize("dynamic", [[], ["version"]])
def test_static_dependencies_do_not_warn(tmp_path, caplog, dynamic):
    write_dependencies(tmp_path, ["pyfiglet==1.0.2"])
    config = tmp_path / "pyproject.toml"
    config.write_text(config.read_text() + f"dynamic = {json.dumps(dynamic)}\n")

    assert collect_requirements(tmp_path, App("app-name")) == ["pyfiglet==1.0.2"]
    assert not caplog.records


@pytest.mark.parametrize("other_source", ["requirements.txt", "resource"])
def test_runpod_in_explicit_worker_dependencies_is_rejected(tmp_path, other_source):
    write_dependencies(tmp_path, ["runpod>=2.4.1"])
    app = App("app-name")
    if other_source == "requirements.txt":
        (tmp_path / "requirements.txt").write_text("runpod==1.8.0\n")
    else:

        @app.queue(name="q", cpu="cpu3c-1-2", dependencies=["runpod==1.8.0"])
        def q():
            pass

    with patch("runpod.apps.build.vendor") as vendor:
        with pytest.raises(BuildError, match="RUNPOD_PACKAGE_SPEC"):
            build_environment(app, tmp_path, scratch_dir=tmp_path / "scratch")
    vendor.assert_not_called()


def test_uv_quickstart_with_sdk_source_uses_client_sdk(tmp_path, monkeypatch):
    monkeypatch.delenv("RUNPOD_PACKAGE_SPEC", raising=False)
    config = tmp_path / "pyproject.toml"
    config.write_text(
        '[project]\nname = "hello-world"\nversion = "0.1.0"\n'
        'description = "Add your description here"\nreadme = "README.md"\n'
        'requires-python = ">=3.12"\ndependencies = ["runpod>=2.4.1"]\n'
        '[tool.uv.sources]\nrunpod = { path = "../runpod-python", editable = true }\n'
    )
    with (
        patch("runpod.apps.build.vendor") as vendor,
        patch("runpod.apps.build.sync_running_package") as sync,
    ):
        result = build_environment(
            App("hello-world"), tmp_path, scratch_dir=tmp_path / "scratch"
        )

    assert collect_requirements(tmp_path, App("hello-world")) == []
    assert all(not dep.lower().startswith("runpod") for dep in vendor.call_args.args[1])
    sync.assert_called_once_with(result.env_dir)


@pytest.fixture(
    params=[
        """[tool.uv.sources]
PACKAGE = [{ index = "pytorch-cu124", marker = "sys_platform == 'linux'" }]
[[tool.uv.index]]
name = "pytorch-cu124"
url = "https://download.pytorch.org/whl/cu124"
explicit = true
""",
        """[tool.poetry.dependencies]
PACKAGE = { source = "pytorch" }
[[tool.poetry.source]]
name = "pytorch"
url = "https://download.pytorch.org/whl/cu124"
priority = "explicit"
""",
    ],
    ids=["uv", "poetry"],
)
def image_package_source(request):
    return request.param


@pytest.mark.parametrize("package", ["torch", "torchvision", "torchaudio", "triton"])
def test_gpu_only_image_packages_allow_local_source_overrides(
    tmp_path, monkeypatch, image_package_source, package
):
    monkeypatch.delenv("RUNPOD_PACKAGE_SPEC", raising=False)
    dependency = "Torch==2.5.1" if package == "torch" else package
    write_dependencies(tmp_path, [dependency, "pyfiglet==1.0.2"])
    config = tmp_path / "pyproject.toml"
    config.write_text(
        config.read_text() + image_package_source.replace("PACKAGE", package)
    )
    app = App("gpu-only")

    @app.queue(name="gpu", gpu="AMPERE_16")
    def gpu():
        pass

    assert collect_requirements(tmp_path, app) == [dependency, "pyfiglet==1.0.2"]
    with (
        patch("runpod.apps.build.vendor") as vendor,
        patch("runpod.apps.build.sync_running_package"),
    ):
        result = build_environment(app, tmp_path, scratch_dir=tmp_path / "scratch")

    vendor.assert_called_once()
    assert dependency not in vendor.call_args.args[1]
    assert "pyfiglet==1.0.2" in vendor.call_args.args[1]
    assert result.excluded == [package]


@pytest.mark.parametrize("mode", ["cpu", "mixed", "custom-gpu", "empty"])
@pytest.mark.parametrize("exclude", [None, ["torch"]])
def test_image_package_sources_stay_blocked_without_gpu_only_images(
    tmp_path, image_package_source, mode, exclude
):
    write_dependencies(tmp_path, ["torch==2.5.1"])
    config = tmp_path / "pyproject.toml"
    config.write_text(
        config.read_text() + image_package_source.replace("PACKAGE", "torch")
    )
    app = App("app-name")
    if mode in {"mixed", "custom-gpu"}:

        @app.queue(
            name="gpu",
            gpu="AMPERE_16",
            image="example/custom:latest" if mode == "custom-gpu" else None,
        )
        def gpu():
            pass

    if mode in {"cpu", "mixed"}:

        @app.queue(name="cpu", cpu="cpu3c-1-2")
        def cpu():
            pass

    with patch("runpod.apps.build.vendor") as vendor:
        with pytest.raises(BuildError) as exc:
            build_environment(
                app, tmp_path, exclude=exclude, scratch_dir=tmp_path / "scratch"
            )

    vendor.assert_not_called()
    assert "dependency 'torch'" in str(exc.value)
    assert "--exclude does not bypass source checks" in str(exc.value)
    assert "GPU-only apps" in str(exc.value)


def test_image_queue_keeps_gpu_only_source_overrides(tmp_path, image_package_source):
    write_dependencies(tmp_path, ["torch==2.5.1"])
    config = tmp_path / "pyproject.toml"
    config.write_text(
        config.read_text() + image_package_source.replace("PACKAGE", "torch")
    )
    app = App("gpu-only")

    @app.queue(name="gpu", gpu="AMPERE_16")
    def gpu():
        pass

    Queue(app=app, name="mock", image="runpod/mock-worker:latest", cpu="cpu3c-1-2")

    assert collect_requirements(tmp_path, app) == ["torch==2.5.1"]


def test_gpu_only_user_exclusion_does_not_bypass_source_checks(
    tmp_path, image_package_source
):
    write_dependencies(tmp_path, ["acme-utils"])
    config = tmp_path / "pyproject.toml"
    config.write_text(
        config.read_text() + image_package_source.replace("PACKAGE", "acme-utils")
    )
    app = App("gpu-only")

    @app.queue(name="gpu", gpu="AMPERE_16")
    def gpu():
        pass

    with patch("runpod.apps.build.vendor") as vendor:
        with pytest.raises(BuildError, match="acme-utils.*--exclude"):
            build_environment(
                app, tmp_path, exclude=["acme-utils"], scratch_dir=tmp_path / "scratch"
            )
    vendor.assert_not_called()


@pytest.mark.parametrize(
    "settings, location",
    [
        (
            '[[tool.uv.index]]\nurl = "https://example.com/simple"\ndefault = true\n',
            "[[tool.uv.index]]",
        ),
        (
            '[tool.uv]\nindex-url = "https://example.com/simple"\n',
            "[tool.uv].index-url",
        ),
        (
            '[[tool.poetry.source]]\nname = "internal"\npriority = "primary"\n',
            "[[tool.poetry.source]]",
        ),
    ],
)
def test_global_source_error_identifies_the_project_wide_setting(
    tmp_path, settings, location
):
    write_dependencies(tmp_path, ["torch", "pyfiglet==1.0.2"])
    config = tmp_path / "pyproject.toml"
    config.write_text(config.read_text() + settings)
    app = App("gpu-only")

    @app.queue(name="gpu", gpu="AMPERE_16")
    def gpu():
        pass

    with patch("runpod.apps.build.vendor") as vendor:
        with pytest.raises(BuildError) as exc:
            build_environment(app, tmp_path, scratch_dir=tmp_path / "scratch")

    vendor.assert_not_called()
    assert str(exc.value).startswith(f"{config}: global package source configuration")
    assert "dependency 'pyfiglet'" in str(exc.value)
    assert location in str(exc.value)
    assert "when resolving project dependencies by name" in str(exc.value)
    assert "direct references" in str(exc.value)
    assert "example.com" not in str(exc.value)


@pytest.mark.parametrize(
    "settings",
    [
        '[[tool.uv.index]]\nurl = "https://example.com/simple"\ndefault = true\n',
        '[[tool.poetry.source]]\nname = "internal"\npriority = "primary"\n',
    ],
)
@pytest.mark.parametrize(
    "requirements, excluded",
    [
        (["torch; sys_platform == 'linux'"], ["torch"]),
        (
            ["torch", "torchvision", "torchaudio", "triton"],
            ["torch", "torchaudio", "torchvision", "triton"],
        ),
    ],
)
def test_gpu_only_image_dependencies_do_not_need_global_index_resolution(
    tmp_path, monkeypatch, settings, requirements, excluded
):
    monkeypatch.delenv("RUNPOD_PACKAGE_SPEC", raising=False)
    write_dependencies(tmp_path, requirements)
    config = tmp_path / "pyproject.toml"
    config.write_text(config.read_text() + settings)
    app = App("gpu-only")

    @app.queue(name="gpu", gpu="AMPERE_16")
    def gpu():
        pass

    assert collect_requirements(tmp_path, app) == requirements
    with (
        patch("runpod.apps.build.vendor") as vendor,
        patch("runpod.apps.build.sync_running_package"),
    ):
        result = build_environment(app, tmp_path, scratch_dir=tmp_path / "scratch")

    vendor.assert_called_once()
    assert all(
        requirement not in vendor.call_args.args[1] for requirement in requirements
    )
    assert result.excluded == excluded


def test_pyproject_read_without_tomli(tmp_path):
    """Builds read pyproject.toml with the standard library, not the tomli backport."""
    import subprocess
    import sys

    write_dependencies(tmp_path, ["pyfiglet==1.0.2"])
    script = (
        "import sys; sys.modules['tomli'] = None\n"
        "from pathlib import Path\n"
        "from runpod.apps.build import _pyproject_requirements\n"
        "print(_pyproject_requirements(Path(sys.argv[1])))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        env={"HOME": str(tmp_path), "PATH": ""},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["['pyfiglet==1.0.2']"]
