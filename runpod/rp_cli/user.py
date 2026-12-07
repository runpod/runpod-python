"""shared command-line helpers."""

import sys

from runpod.cli import user

sys.modules[__name__] = user
