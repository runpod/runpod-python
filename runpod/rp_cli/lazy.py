"""a click group whose subcommands are imported only when they are used.

`rp --help` and shell completion only need each subcommand's name and one-line
summary, but resolving a command object means importing its module (and with it
paramiko, aiohttp, requests, rich, ...). Registering a name, an import path and
the command's help text lets the group list and describe commands without any
of those imports; the real command is loaded when it is invoked or when its own
`--help` is rendered.
"""

import importlib
from dataclasses import dataclass
from typing import Dict, Optional

import click


@dataclass(frozen=True)
class LazyCommand:
    """where to find a subcommand and the summary used to list it.

    `summary` must equal the first paragraph of the loaded command's help,
    which is all click uses for the one-line listing, so the output is identical
    to the eager one; a test compares the two.
    """

    name: str
    target: str
    summary: str

    def load(self) -> click.Command:
        module_path, _, attribute = self.target.partition(":")
        return getattr(importlib.import_module(module_path), attribute)


class LazyGroup(click.Group):
    """click.Group that resolves registered subcommands on first use."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.lazy_commands: Dict[str, LazyCommand] = {}
        self._describing = False

    def add_lazy_command(self, name: str, target: str, summary: str) -> None:
        """register `target` ("package.module:attribute") under `name`."""
        self.lazy_commands[name] = LazyCommand(name, target, summary)

    def list_commands(self, ctx: click.Context):
        return sorted({*super().list_commands(ctx), *self.lazy_commands})

    def get_command(self, ctx: click.Context, cmd_name: str) -> Optional[click.Command]:
        command = super().get_command(ctx, cmd_name)
        if command is not None:
            return command
        lazy = self.lazy_commands.get(cmd_name)
        if lazy is None:
            return None
        if self._describing:
            return click.Command(lazy.name, help=lazy.summary)
        command = lazy.load()
        self.add_command(command, lazy.name)
        return command

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        self._describing = True
        try:
            super().format_commands(ctx, formatter)
        finally:
            self._describing = False

    def shell_complete(self, ctx: click.Context, incomplete: str):
        self._describing = True
        try:
            return super().shell_complete(ctx, incomplete)
        finally:
            self._describing = False
