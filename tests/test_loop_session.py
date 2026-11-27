"""tests for the shared per-loop aiohttp session module."""

import subprocess
import sys


def test_import_does_not_load_aiohttp():
    """importing the module stays cheap so lazy importers keep their gains."""
    script = (
        "import sys\n"
        "import runpod.loop_session\n"
        "print('aiohttp' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"
