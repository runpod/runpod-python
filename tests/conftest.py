"""suite-wide fixtures."""

import pytest

from runpod.apps import images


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
