"""`rp --help`, shell completion and ssh helpers must not pay for heavy imports.

The root help is compared byte for byte with the output captured before the
command groups became lazy, and every command path must still render help.
"""

import inspect
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from runpod.rp_cli.main import cli

GOLDEN_ROOT_HELP = Path(__file__).parent / "golden" / "root_help.txt"

HEAVY_MODULES = [
    "paramiko",
    "cryptography",
    "aiohttp",
    "requests",
    "colorama",
    "rich",
    "prettytable",
]


def _run_isolated(code: str, env_extra=None) -> subprocess.CompletedProcess:
    """Fresh interpreter so test ordering cannot pollute sys.modules."""
    env = {k: v for k, v in os.environ.items() if k != "RUNPOD_API_KEY"}
    env.update({"COLUMNS": "80", "NO_COLOR": "1"})
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _command_paths(command: click.Command, prefix=()):
    """every command path, loading lazy groups as it goes."""
    yield list(prefix)
    if not isinstance(command, click.Group):
        return
    ctx = click.Context(command)
    for name in command.list_commands(ctx):
        sub = command.get_command(ctx, name)
        yield from _command_paths(sub, (*prefix, name))


ALL_PATHS = list(_command_paths(cli))


def test_root_help_is_byte_identical_to_the_pre_lazy_output():
    result = _run_isolated(
        """
        import sys
        from runpod.rp_cli.main import cli
        try:
            cli(["--help"], prog_name="rp")
        except SystemExit:
            pass
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == GOLDEN_ROOT_HELP.read_text()


@pytest.mark.parametrize("columns", ["40", "60", "200"])
def test_root_help_truncation_matches_loaded_commands(columns):
    """lazy summaries must truncate exactly like the real commands do."""
    code = """
        import sys
        import click
        from runpod.rp_cli.main import cli
        CTX = click.Context(cli)
        {warm}
        try:
            cli(["--help"], prog_name="rp")
        except SystemExit:
            pass
        """
    lazy = _run_isolated(code.format(warm="pass"), {"COLUMNS": columns})
    loaded = _run_isolated(
        code.format(
            warm="[cli.get_command(CTX, n) for n in cli.list_commands(CTX)]"
        ),
        {"COLUMNS": columns},
    )
    assert lazy.returncode == loaded.returncode == 0
    assert lazy.stdout == loaded.stdout


@pytest.mark.parametrize("path", ALL_PATHS, ids=lambda p: " ".join(p) or "root")
def test_every_command_renders_help(path):
    result = CliRunner().invoke(cli, [*path, "--help"])
    assert result.exit_code == 0, result.output
    assert "Usage:" in result.output


def test_root_help_does_not_load_heavy_modules():
    result = _run_isolated(
        f"""
        import json, sys
        from runpod.rp_cli.main import cli
        try:
            cli(["--help"], prog_name="rp")
        except SystemExit:
            pass
        print(json.dumps([m for m in {HEAVY_MODULES!r} if m in sys.modules]))
        """
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1]) == []


def test_shell_completion_lists_commands_without_heavy_modules():
    result = _run_isolated(
        f"""
        import json, sys
        from runpod.rp_cli.main import cli
        try:
            cli(prog_name="rp")
        except SystemExit:
            pass
        sys.stderr.write(json.dumps([m for m in {HEAVY_MODULES!r} if m in sys.modules]))
        """,
        {"_RP_COMPLETE": "bash_complete", "COMP_WORDS": "rp ", "COMP_CWORD": "1"},
    )
    names = {line.split(",")[-1] for line in result.stdout.splitlines()}
    assert {"pod", "ssh", "volume", "endpoint", "catalog", "flash"} <= names
    assert json.loads(result.stderr.strip().splitlines()[-1]) == []


def test_mistyped_lazy_command_suggests_the_close_match():
    """click suggests from self.commands, which holds no unloaded lazy commands."""
    result = _run_isolated(
        """
        from runpod.rp_cli.main import cli
        try:
            cli(["pdo"], prog_name="rp")
        except SystemExit:
            pass
        """
    )
    assert "No such command 'pdo'." in result.stderr
    assert "Did you mean 'pod'?" in result.stderr


def test_ssh_helpers_import_without_paramiko_or_colorama_side_effects():
    result = _run_isolated(
        """
        import json, sys
        before = sys.stdout
        import runpod.cli.groups.ssh.functions
        import runpod.cli.utils.ssh_cmd
        import runpod.cli.utils.rp_userspace
        print(json.dumps([m for m in ["paramiko", "colorama"] if m in sys.modules]))
        print(sys.stdout is before)
        """
    )
    assert result.returncode == 0, result.stderr
    loaded, unwrapped = result.stdout.strip().splitlines()[-2:]
    assert json.loads(loaded) == []
    assert unwrapped == "True"


@pytest.mark.parametrize("name", sorted(cli.lazy_commands))
def test_lazy_summaries_match_the_real_commands(name):
    """the registry copies each command's summary line; guard against drift."""
    lazy = cli.lazy_commands[name]
    real = cli.get_command(click.Context(cli), name)
    assert lazy.summary == inspect.cleandoc(real.help or "").split("\n\n")[0]


def test_ssh_pod_id_shorthand_still_dispatches_to_connect():
    from unittest.mock import patch

    with patch("runpod.cli.utils.ssh_cmd.SSHConnection") as connection:
        result = CliRunner().invoke(cli, ["ssh", "pod123"])
    assert result.exit_code == 0, result.output
    connection.assert_called_once_with("pod123")
