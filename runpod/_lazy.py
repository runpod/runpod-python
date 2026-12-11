"""deferred imports for heavy third-party modules."""

import importlib
from types import ModuleType
from typing import Any


class LazyModule:
    """stand-in for a module that is imported on first attribute access.

    keeps heavy third-party imports (aiohttp, paramiko, ...) out of bare
    package imports until the code that needs them actually runs. Reads reach
    the real module; an attribute patched on the stand-in (as in
    `patch("pkg.module.aiohttp.ClientSession")`) shadows it for that module only.
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._module: ModuleType | None = None

    def __getattr__(self, attribute: str) -> Any:
        if self._module is None:
            self._module = importlib.import_module(self._name)
        return getattr(self._module, attribute)
