"""Type checkers must see aiohttp.ClientResponse behind the lazy aiohttp import.

runpod.apps.utils.http defers aiohttp through a LazyModule stand-in, which a
type checker cannot resolve as a type, so the response hint needs an import
under TYPE_CHECKING.
"""

import textwrap

from mypy import api as mypy_api

CONSUMER = textwrap.dedent(
    """
    from runpod.apps.utils.http import raise_for_status

    reveal_type(raise_for_status)
    """
)


def test_raise_for_status_response_is_typed():
    # follow-imports=silent matches how mypy treats an installed package:
    # its definitions are used, its own internal errors are not reported.
    stdout, stderr, status = mypy_api.run(
        [
            "--config-file=",
            "--no-incremental",
            "--ignore-missing-imports",
            "--follow-imports=silent",
            "-c",
            CONSUMER,
        ]
    )
    revealed = [line for line in stdout.splitlines() if "Revealed type" in line]

    assert status == 0, stdout + stderr
    assert len(revealed) == 1, stdout
    assert "response: aiohttp.client_reqrep.ClientResponse" in revealed[0], stdout
