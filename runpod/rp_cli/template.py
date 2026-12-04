"""shared command-line helpers."""

import sys

from runpod.cli import template

sys.modules[__name__] = template
