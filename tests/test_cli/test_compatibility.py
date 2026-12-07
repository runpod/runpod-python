"""compatibility imports for resource commands."""

from importlib import import_module

import pytest
from click.testing import CliRunner


@pytest.mark.parametrize("name", ["template", "user", "datacenter"])
def test_compatibility_modules_share_canonical_commands(name):
    canonical = import_module(f"runpod.cli.{name}")
    compatibility = import_module(f"runpod.rp_cli.{name}")
    main = import_module("runpod.cli.main")

    assert compatibility is canonical
    assert import_module("runpod.rp_cli.main") is main
    assert main.cli.commands[name] is getattr(compatibility, name)

    result = CliRunner().invoke(getattr(compatibility, name), ["--help"])
    assert result.exit_code == 0, result.output
    assert "Usage:" in result.output
