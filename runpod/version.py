"""runpod-python version.

The version comes first from runpod/_version.py, which setuptools-scm writes
into the package at build time and which ships in every wheel. Reading it from
the package tree keeps the version tied to the code that is actually imported.
importlib.metadata resolves whichever runpod dist-info comes first on sys.path,
which can belong to a different install. For example, a deploy artifact that
bundles the client's runpod tree (without dist-info) over a worker image that
has an older runpod installed. The metadata lookup is the fallback for trees
without a generated module, such as a source checkout that was never installed.
"""

import sys
from typing import TYPE_CHECKING

UNKNOWN_VERSION = "unknown"

_METADATA_NAMES = ("PackageNotFoundError", "version")

# importlib.reload re-runs this module in the same namespace; drop names that
# __getattr__ cached so they rebind from importlib.metadata, as the former
# eager import did on reload
for _name in _METADATA_NAMES:
    globals().pop(_name, None)
del _name

# the public names this module exported before the metadata names went lazy
__all__ = ["PackageNotFoundError", "UNKNOWN_VERSION", "get_version", "version"]

# type checkers cannot see through __getattr__; keep the real definitions
# visible (tests/test_init_typing.py keeps this in sync with _METADATA_NAMES)
if TYPE_CHECKING:
    from importlib.metadata import PackageNotFoundError as PackageNotFoundError
    from importlib.metadata import version as version


def __getattr__(name):
    """expose importlib.metadata's `version` and `PackageNotFoundError` lazily.

    importing importlib.metadata costs several ms, and built wheels never need
    it because they ship runpod/_version.py. The names stay available on this
    module for existing `from runpod.version import version` users.
    """
    if name not in _METADATA_NAMES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import metadata  # pylint: disable=import-outside-toplevel

    # bind on first read so later patches of importlib.metadata do not change
    # this module's attribute, matching the former eager import
    value = getattr(metadata, name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_METADATA_NAMES))


def get_version() -> str:
    """Get the version of the runpod package tree being imported."""
    try:
        from ._version import __version__ as generated_version
    except ImportError:
        pass
    else:
        return generated_version

    module = sys.modules[__name__]
    try:
        return module.version("runpod")
    except module.PackageNotFoundError:
        return UNKNOWN_VERSION


__version__ = get_version()
