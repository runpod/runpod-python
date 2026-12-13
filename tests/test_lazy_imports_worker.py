"""Import-weight and public-surface guards for `import runpod` / `runpod.serverless`.

Heavy modules must stay out of ``sys.modules`` after a bare import (cold start
cost for every serverless worker and for tools that only need ``runpod``), while
every name that was importable before must still resolve.
"""

import importlib.util
import json
import subprocess
import sys
import textwrap

import pytest

# built wheels ship the generated runpod/_version.py; a source checkout that was
# never installed lacks it and reads the version from package metadata, so
# runpod._version and importlib.metadata are only expected in the first layout
HAS_GENERATED_VERSION = importlib.util.find_spec("runpod._version") is not None
GENERATED_VERSION_NAMES = ["_version"] if HAS_GENERATED_VERSION else []
METADATA_MODULES = ["importlib.metadata"] if HAS_GENERATED_VERSION else []

# names present on the package before the lazy-import refactor (dunders excluded)
RUNPOD_NAMES = [
    "DEFAULT_PROFILE",
    "SSH_KEY_PATH",
    "_LAZY_ATTRS",
    "_health",
    "_load_api_key",
    "_selected_profile",
    "_startup",
    *GENERATED_VERSION_NAMES,
    "api_key",
    "cli",
    "endpoint_url_base",
    "importlib",
    "logging",
    "os",
    "profile",
    "run_import_checks",
    "version",
]
SERVERLESS_NAMES = [
    "Any",
    "RunPodLogger",
    "VolumeCache",
    "_get_realtime_concurrency",
    "_get_realtime_port",
    "_has_prestart_hooks",
    "_set_config_args",
    "_signal_handler",
    "_validate_prestart_mode",
    "argparse",
    "json",
    "log",
    "modules",
    "os",
    "parser",
    "progress_update",
    "register_fitness_check",
    "register_prestart_hook",
    "runpod_version",
    "signal",
    "start",
    "sys",
    "time",
    "utils",
    "worker",
]

HEAVY_FOR_BARE_RUNPOD = [
    "aiohttp",
    "yarl",
    "tomlkit",
    "tomli",
    *METADATA_MODULES,
    "requests",
]
HEAVY_FOR_SERVERLESS = [
    "aiohttp",
    "aiohttp_retry",
    "yarl",
    "tomlkit",
    "tomli",
    *METADATA_MODULES,
    "requests",
    "runpod.serverless.utils.rp_download",
    "runpod.serverless.utils.rp_ssrf",
    "runpod.serverless.utils.rp_upload",
    "runpod.serverless.utils.rp_volume_cache",
]


def _run_isolated(code: str, env_extra=None) -> subprocess.CompletedProcess:
    """Run code in a fresh interpreter so test ordering cannot pollute sys.modules."""
    import os

    env = {k: v for k, v in os.environ.items() if k != "RUNPOD_API_KEY"}
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _loaded_after_import(statement: str, modules: list[str]) -> list[str]:
    result = _run_isolated(
        f"""
        import json, sys
        {statement}
        print(json.dumps([m for m in {modules!r} if m in sys.modules]))
        """
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_import_runpod_does_not_load_heavy_modules():
    assert _loaded_after_import("import runpod", HEAVY_FOR_BARE_RUNPOD) == []


def test_import_serverless_does_not_load_heavy_modules():
    assert _loaded_after_import("import runpod.serverless", HEAVY_FOR_SERVERLESS) == []


def test_runpod_names_still_resolve():
    result = _run_isolated(
        f"""
        import runpod
        missing = [n for n in {RUNPOD_NAMES!r} if not hasattr(runpod, n)]
        print(missing)
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"


def test_serverless_names_still_resolve():
    result = _run_isolated(
        f"""
        import runpod.serverless as s
        missing = [n for n in {SERVERLESS_NAMES!r} if not hasattr(s, n)]
        print(missing)
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"


def test_from_imports_of_public_serverless_names():
    result = _run_isolated(
        """
        from runpod.serverless import (
            VolumeCache, progress_update, register_fitness_check,
            register_prestart_hook, runpod_version, start, worker, utils, modules,
        )
        from runpod.serverless.utils import (
            download_files_from_urls, upload_file_to_bucket,
            upload_in_memory_object, VolumeCache as V2,
        )
        from runpod.endpoint.runner import Job
        assert V2 is VolumeCache
        print("ok")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_api_key_assignment_and_env_resolution():
    result = _run_isolated(
        """
        import os
        import runpod
        # set after the import so import-time capture of the env would fail
        os.environ["RUNPOD_API_KEY"] = "from-env"
        assert runpod.api_key == "from-env"
        runpod.api_key = "assigned"
        assert runpod.api_key == "assigned"
        print("ok")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_version_module_still_exposes_metadata_names():
    result = _run_isolated(
        f"""
        import sys
        import runpod.version as v
        if {HAS_GENERATED_VERSION!r}:
            assert "importlib.metadata" not in sys.modules
        from runpod.version import PackageNotFoundError, version
        assert callable(version) and issubclass(PackageNotFoundError, Exception)
        print("ok")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_reload_re_resolves_api_key_from_environment():
    result = _run_isolated(
        """
        import importlib, os
        import runpod
        os.environ["RUNPOD_API_KEY"] = "first"
        importlib.reload(runpod)
        assert runpod.api_key == "first"
        os.environ["RUNPOD_API_KEY"] = "second"
        importlib.reload(runpod)
        assert runpod.api_key == "second"
        print("ok")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_api_key_assigned_during_first_load_is_not_overwritten():
    result = _run_isolated(
        """
        import runpod

        original_loader = runpod._load_api_key

        def loader_racing_with_assignment():
            # another thread assigns the key while the credential store is read
            runpod.api_key = "assigned-during-load"
            return original_loader()

        runpod._load_api_key = loader_racing_with_assignment
        assert runpod.api_key == "assigned-during-load"
        assert runpod.__dict__["api_key"] == "assigned-during-load"
        print("ok")
        """,
        env_extra={"RUNPOD_API_KEY": "from-env"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


@pytest.mark.parametrize(
    ("package", "names"),
    [
        ("runpod.serverless", ["VolumeCache", "progress_update", "utils", "worker"]),
        (
            "runpod.serverless.utils",
            [
                "download_files_from_urls",
                "upload_file_to_bucket",
                "upload_in_memory_object",
                "VolumeCache",
                "rp_download",
                "rp_upload",
                "rp_volume_cache",
            ],
        ),
    ],
)
def test_dir_lists_lazy_exports_without_importing_them(package, names):
    result = _run_isolated(
        f"""
        import importlib, json, sys
        before = set(sys.modules)
        module = importlib.import_module({package!r})
        loaded = set(sys.modules) - before
        listed = dir(module)
        assert set(sys.modules) - before == loaded, "dir() imported modules"
        print(json.dumps([n for n in {names!r} if n not in listed]))
        """
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == []


def test_utils_submodule_attributes_resolve_on_fresh_import():
    result = _run_isolated(
        """
        import sys
        import runpod.serverless.utils as utils
        assert "runpod.serverless.utils.rp_download" not in sys.modules
        assert callable(utils.rp_download.download_files_from_urls)
        assert callable(utils.rp_upload.upload_file_to_bucket)
        assert utils.rp_volume_cache.VolumeCache is utils.VolumeCache
        assert set(utils.__all__) == {
            "download_files_from_urls", "upload_file_to_bucket",
            "upload_in_memory_object", "VolumeCache",
        }
        print("ok")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_runpod_dir_lists_deferred_and_lazy_names_without_resolving_them():
    result = _run_isolated(
        """
        import json, sys
        import runpod
        before = set(sys.modules)
        listed = dir(runpod)
        assert set(sys.modules) == before, "dir() imported modules"
        assert "api_key" not in runpod.__dict__, "dir() resolved api_key"
        resolved = [n for n in runpod._LAZY_ATTRS if n in runpod.__dict__]
        assert resolved == [], f"dir() resolved lazy names: {resolved}"
        expected = ["api_key", *runpod._LAZY_ATTRS]
        print(json.dumps([n for n in expected if n not in listed]))
        """
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == []


def test_version_metadata_names_are_stable_after_first_read():
    result = _run_isolated(
        """
        import importlib.metadata
        import runpod.version as v
        original = v.version
        original_error = v.PackageNotFoundError
        importlib.metadata.version = lambda _name: "patched"
        importlib.metadata.PackageNotFoundError = LookupError
        assert v.version is original
        assert v.PackageNotFoundError is original_error
        print("ok")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_version_reload_rebinds_metadata_names():
    result = _run_isolated(
        """
        import importlib
        import importlib.metadata
        import runpod.version as v
        v.version
        v.PackageNotFoundError
        patched = lambda _name: "patched"
        importlib.metadata.version = patched
        importlib.metadata.PackageNotFoundError = LookupError
        importlib.reload(v)
        assert v.version is patched
        assert v.PackageNotFoundError is LookupError
        print("ok")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_version_dir_and_wildcard_expose_metadata_names():
    result = _run_isolated(
        """
        import runpod.version as v
        assert {"PackageNotFoundError", "version"} <= set(dir(v)), dir(v)
        namespace = {}
        exec("from runpod.version import *", namespace)
        assert callable(namespace["version"])
        assert issubclass(namespace["PackageNotFoundError"], Exception)
        assert callable(namespace["get_version"])
        assert namespace["UNKNOWN_VERSION"] == "unknown"
        assert "sys" not in namespace and "TYPE_CHECKING" not in namespace
        print("ok")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
