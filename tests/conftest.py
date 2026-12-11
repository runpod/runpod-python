"""Suite-wide hooks and fixtures.

Fails the run if it leaves processes behind, and pins the interpreter
version that apps payloads are built for.
"""

import os
import uuid

import psutil
import pytest

from runpod.apps import images
from tests.process_guard import SESSION_MARKER_ENV, reap_leaks

LEAK_GRACE_SECONDS = 5

_session_marker = uuid.uuid4().hex


def pytest_sessionstart(session):
    os.environ[SESSION_MARKER_ENV] = _session_marker


def pytest_sessionfinish(session, exitstatus):
    leaks = reap_leaks(_session_marker, psutil.Process(), LEAK_GRACE_SECONDS)
    if not leaks:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(
            "processes left running after the test session (kill attempted):", red=True
        )
        for leak in leaks:
            reporter.write_line(f"  {leak}", red=True)
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture(autouse=True)
def pinned_local_python(monkeypatch):
    """pin the interpreter version that apps payloads are built for.

    dev, task and deploy payloads pick a runtime image matching the local
    interpreter, which raises on a python without published images. pinning
    keeps payload tests independent of the interpreter running the suite.
    tests of local_python_version itself import the real function directly.
    """
    monkeypatch.setattr(
        images, "local_python_version", lambda: images.DEFAULT_PYTHON_VERSION
    )
