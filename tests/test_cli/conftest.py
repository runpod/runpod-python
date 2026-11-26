"""Shared CLI test fixtures."""

import pytest

from runpod.cli.utils import rp_known_hosts


@pytest.fixture(autouse=True)
def isolated_known_hosts(tmp_path, monkeypatch):
    """Keep CLI tests from reading or writing the real ~/.runpod/known_hosts."""
    path = str(tmp_path / "runpod_home" / "known_hosts")
    monkeypatch.setattr(rp_known_hosts, "KNOWN_HOSTS_PATH", path)
    return path
