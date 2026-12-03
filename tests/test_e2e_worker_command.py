"""Tests for the e2e worker start command built for the mock-worker image."""

import ast
import re
import shlex
import subprocess
import tomllib
from pathlib import Path

from tests.e2e.worker_command import WORKER_PYTHON, build_docker_args

REPO_ROOT = Path(__file__).resolve().parents[1]
HANDLER_CMD = "python3 -u /handler.py --generator"
GIT_REF = "0123abcd"


def _inner_script(docker_args: str) -> str:
    argv = shlex.split(docker_args)
    assert argv[:2] == ["/bin/bash", "-c"]
    assert len(argv) == 3
    return argv[2]


def test_without_git_ref_runs_command_unchanged():
    assert build_docker_args(HANDLER_CMD, None) == HANDLER_CMD


def test_without_base_args_runs_default_handler():
    assert build_docker_args("", None) == "python -u /handler.py"


def _floor(spec: str) -> str:
    floor = re.fullmatch(r">=(\d+\.\d+)", spec)
    assert floor is not None, f"unexpected Python requirement: {spec!r}"
    return floor.group(1)


def _setup_py_python_requires() -> str:
    tree = ast.parse((REPO_ROOT / "setup.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "python_requires":
            return ast.literal_eval(node.value)
    raise AssertionError("setup.py has no python_requires")


def test_worker_python_matches_pyproject_floor():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())

    assert WORKER_PYTHON == _floor(pyproject["project"]["requires-python"])


def test_worker_python_matches_setup_py_floor():
    assert WORKER_PYTHON == _floor(_setup_py_python_requires())


def test_git_ref_script_is_valid_bash():
    script = _inner_script(build_docker_args(HANDLER_CMD, GIT_REF))

    subprocess.run(["bash", "-n", "-c", script], check=True)


def test_git_ref_installs_sdk_into_floor_python_before_handler():
    """The image ships an older Python, so the SDK goes into a uv venv."""
    script = _inner_script(build_docker_args(HANDLER_CMD, GIT_REF))
    install_url = f"git+https://github.com/runpod/runpod-python@{GIT_REF}"

    venv_at = script.index(f"uv venv --python {WORKER_PYTHON} ")
    activate_at = script.index("bin/activate")
    install_at = script.index(f"uv pip install {install_url}")
    handler_at = script.index(HANDLER_CMD)

    assert venv_at < activate_at < install_at < handler_at
    assert script.endswith(HANDLER_CMD)


def test_git_ref_script_has_no_shell_expansions():
    """dockerArgs pass through the platform before bash; keep them literal."""
    script = _inner_script(build_docker_args(HANDLER_CMD, GIT_REF))

    assert "$" not in script
    assert '"' not in script
