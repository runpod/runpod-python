"""shared command-line helpers."""

import sys

from runpod.cli import datacenter

sys.modules[__name__] = datacenter
