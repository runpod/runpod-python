"""Type checkers must see the real definitions behind runpod's lazy root names.

runpod resolves its public names through a PEP 562 __getattr__, which a type
checker reads as untyped. The package ships py.typed, so consumers annotating
with root names (runpod.Endpoint, runpod.AsyncioJob) need explicit imports
under TYPE_CHECKING that mirror the lazy table.
"""

import ast
import importlib
import textwrap
from pathlib import Path

import pytest
from mypy import api as mypy_api

import runpod

INIT_PATH = Path(runpod.__file__)

CONSUMER = textwrap.dedent(
    """
    import runpod

    async def poll(job: runpod.AsyncioJob) -> str:
        return await job.status()

    def build(endpoint_id: str) -> runpod.Endpoint:
        return runpod.Endpoint(endpoint_id)

    reveal_type(runpod.Endpoint)
    reveal_type(runpod.create_pod)
    """
)


def _type_checking_imports() -> dict[str, str]:
    """Map each name imported under `if TYPE_CHECKING:` to its module."""
    tree = ast.parse(INIT_PATH.read_text())
    imports: dict[str, str] = {}
    for node in tree.body:
        is_type_checking = (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
        )
        if not is_type_checking:
            continue
        for stmt in node.body:
            assert isinstance(stmt, ast.ImportFrom), ast.dump(stmt)
            for alias in stmt.names:
                imports[alias.asname or alias.name] = stmt.module or ""
    return imports


def _lazy_imports() -> dict[str, str]:
    """The lazy table as TYPE_CHECKING imports: submodules import from the parent."""
    imports = {}
    for name, module in runpod._LAZY_ATTRS.items():
        if module == f"runpod.{name}":
            module = "runpod"
        imports[name] = module
    return imports


def test_every_lazy_name_has_a_typed_import():
    assert _type_checking_imports() == _lazy_imports()


def test_consumer_sees_root_definitions():
    # follow-imports=silent matches how mypy treats an installed package:
    # its definitions are used, its own internal errors are not reported.
    stdout, stderr, status = mypy_api.run(
        [
            "--config-file=",
            "--no-incremental",
            "--ignore-missing-imports",
            "--follow-imports=silent",
            "-c",
            CONSUMER,
        ]
    )
    revealed = [line for line in stdout.splitlines() if "Revealed type" in line]

    assert status == 0, stdout + stderr
    assert len(revealed) == 2, stdout
    assert "-> runpod.endpoint.runner.Endpoint" in revealed[0], stdout
    assert 'Revealed type is "def (' in revealed[1], stdout


# submodules whose lazy names also need TYPE_CHECKING imports, with the names
# each one resolves through __getattr__
LAZY_SUBMODULE_NAMES = {
    "runpod.serverless": ("_LAZY_ATTRS",),
    "runpod.serverless.utils": ("_LAZY_ATTRS", "_LAZY_SUBMODULES"),
    "runpod.version": ("_METADATA_NAMES",),
}

SUBMODULE_CONSUMER = textwrap.dedent(
    """
    from runpod.serverless import VolumeCache, progress_update, utils, worker
    from runpod.serverless.utils import download_files_from_urls, upload_in_memory_object
    from runpod.version import PackageNotFoundError, version

    download_files_from_urls(123, 456)

    reveal_type(progress_update)
    reveal_type(VolumeCache)
    reveal_type(utils.upload_file_to_bucket)
    reveal_type(worker.main)
    reveal_type(upload_in_memory_object)
    reveal_type(version)
    reveal_type(PackageNotFoundError)
    """
)


def _type_checking_names(path: Path) -> set[str]:
    """Names bound by imports under `if TYPE_CHECKING:` in the module at path."""
    tree = ast.parse(path.read_text())
    names: set[str] = set()
    for node in tree.body:
        is_type_checking = (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
        )
        if not is_type_checking:
            continue
        for stmt in node.body:
            assert isinstance(stmt, ast.ImportFrom), ast.dump(stmt)
            names.update(alias.asname or alias.name for alias in stmt.names)
    return names


@pytest.mark.parametrize("module_name", sorted(LAZY_SUBMODULE_NAMES))
def test_every_lazy_submodule_name_has_a_typed_import(module_name):
    module = importlib.import_module(module_name)
    attr_names = LAZY_SUBMODULE_NAMES[module_name]
    expected = set().union(*(getattr(module, attr) for attr in attr_names))

    assert _type_checking_names(Path(module.__file__)) == expected


def test_consumer_sees_submodule_definitions():
    stdout, stderr, status = mypy_api.run(
        [
            "--config-file=",
            "--no-incremental",
            "--ignore-missing-imports",
            "--follow-imports=silent",
            "-c",
            SUBMODULE_CONSUMER,
        ]
    )
    errors = [line for line in stdout.splitlines() if ": error:" in line]
    revealed = [line for line in stdout.splitlines() if "Revealed type" in line]

    assert status == 1, stdout + stderr
    assert len(errors) == 2, stdout
    assert all("download_files_from_urls" in line for line in errors), stdout
    assert len(revealed) == 7, stdout
    assert not [line for line in revealed if line.endswith('Revealed type is "Any"')], (
        stdout
    )
