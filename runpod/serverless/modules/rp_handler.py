"""Retrieve handler info. """

import inspect
from collections.abc import Callable


def is_generator(handler: Callable) -> bool:
    """Check if handler is a generator function."""
    return inspect.isgeneratorfunction(handler) or inspect.isasyncgenfunction(handler)
