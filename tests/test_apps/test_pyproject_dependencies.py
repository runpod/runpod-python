"""project dependencies used by app builds."""

import json
from unittest.mock import patch

import pytest

from runpod.apps import App
from runpod.apps.app import _clear_registry
from runpod.apps.build import BuildError, build_environment, collect_requirements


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
        '[project.optional-dependencies]\ndev = ["pytest"]\n'
        '[dependency-groups]\ntest = ["pytest-cov"]\n'
        '[build-system]\nrequires = ["setuptools"]\n',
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


@pytest.mark.parametrize(
    "contents",
    [
        "[project\n",
        'project = "not-a-table"\n',
        '[project]\ndependencies = "pyfiglet"\n',
        '[project.dependencies]\npyfiglet = "1.0.2"\n',
        "[project]\ndependencies = [42]\n",
        '[project]\ndependencies = ["--index-url=https://example.com"]\n',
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


def test_runpod_in_pyproject_fails_before_vendoring(tmp_path):
    write_dependencies(tmp_path, ["runpod==1.8.0"])
    with patch("runpod.apps.build.vendor") as vendor:
        with pytest.raises(BuildError, match="RUNPOD_PACKAGE_SPEC"):
            build_environment(
                App("app-name"), tmp_path, scratch_dir=tmp_path / "scratch"
            )
    vendor.assert_not_called()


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
