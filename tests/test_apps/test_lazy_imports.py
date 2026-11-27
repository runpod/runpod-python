"""Import-weight and public-surface guards for `import runpod.apps`.

The HTTP stack (aiohttp, yarl) is only needed once a request is made, so a bare
import of the apps package must not load it, while every previously importable
name must keep resolving.
"""

import json
import os
import subprocess
import sys
import textwrap

import pytest

# names present on runpod.apps before the lazy-import change (dunders excluded)
APPS_NAMES = ["Api", "ApiHandle", "App", "AppError", "AppHTTPError", "Context", "DataCenter", "EndpointNotFound", "FunctionHandle", "GlobalVolume", "Job", "JobStatusError", "Model", "NetworkVolume", "Queue", "RemoteExecutionError", "ResourceKind", "ResourceSpec", "RouteSpec", "ScheduleNotSupported", "Secret", "Task", "Volume", "app", "context", "current_context", "datacenter", "delete", "discovery_state", "entrypoint", "errors", "get", "get_registered_apps", "gpu", "handles", "init", "invoker", "is_local", "job", "local_entrypoint", "markers", "model", "patch", "post", "protocol", "put", "schedule", "secret", "serialization", "spec", "stubs", "targets", "utils", "volume"]

HEAVY_MODULES = ["aiohttp", "yarl", "aiodns", "multidict"]


def _run_isolated(code: str) -> subprocess.CompletedProcess:
    """Fresh interpreter: test ordering cannot pollute sys.modules."""
    env = {k: v for k, v in os.environ.items() if k != "RUNPOD_API_KEY"}
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


@pytest.mark.parametrize("module", HEAVY_MODULES)
def test_import_apps_does_not_load_heavy_module(module):
    result = _run_isolated(
        f"""
        import sys
        import runpod.apps
        print({module!r} in sys.modules)
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"


def test_every_previous_public_name_still_resolves():
    result = _run_isolated(
        f"""
        import runpod.apps as apps
        print([n for n in {APPS_NAMES!r} if not hasattr(apps, n)])
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"


def test_all_entries_resolve_and_star_import_works():
    result = _run_isolated(
        """
        import runpod.apps as apps
        assert all(hasattr(apps, n) for n in apps.__all__)
        ns = {}
        exec("from runpod.apps import *", ns)
        print("ok")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_error_url_is_redacted_after_lazy_yarl_import():
    result = _run_isolated(
        """
        from runpod.apps.errors import AppHTTPError
        err = AppHTTPError("GET", "https://user:pw@example.com/p?token=1#frag", 500)
        print(err.url)
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "https://example.com/p"
