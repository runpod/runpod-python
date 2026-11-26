"""
Runpod | CLI | Utils | Known Hosts

Trust-on-first-use host key pinning for pod SSH connections.

Host keys live in a runpod-owned file (not ~/.ssh/known_hosts) so the CLI
never touches the user's own SSH trust store. An unknown host is trusted and
recorded on first contact; a host whose key later changes is rejected, which
is what stops a man-in-the-middle after the first connection.

The file deliberately sits next to, not inside, the SSH_KEY_PATH directory:
key discovery treats every regular file in that directory as a private key.
"""

import os

import paramiko

KNOWN_HOSTS_PATH = os.path.expanduser("~/.runpod/known_hosts")

_DIR_MODE = 0o700
_FILE_MODE = 0o600


def ensure_known_hosts_file():
    """Create the known_hosts file (0600) and its directory (0700) if missing.

    Returns:
        str: Path to the known_hosts file.
    """
    path = KNOWN_HOSTS_PATH
    os.makedirs(os.path.dirname(path), mode=_DIR_MODE, exist_ok=True)
    # O_CREAT with an explicit mode avoids a window where the file is
    # world-readable; an existing file keeps whatever mode the user set.
    os.close(os.open(path, os.O_CREAT | os.O_APPEND, _FILE_MODE))
    return path


class TrustOnFirstUsePolicy(paramiko.MissingHostKeyPolicy):
    """Record unknown host keys. Changed keys never reach this policy.

    paramiko only calls a policy when the host has no stored key; a stored
    key that does not match raises BadHostKeyException on its own.
    """

    def __init__(self, path):
        self.path = path

    def missing_host_key(self, client, hostname, key):
        client.get_host_keys().add(hostname, key.get_name(), key)
        client.save_host_keys(self.path)


def apply_host_key_policy(client):
    """Make a paramiko client pin host keys in the runpod known_hosts file."""
    path = ensure_known_hosts_file()
    client.load_host_keys(path)
    client.set_missing_host_key_policy(TrustOnFirstUsePolicy(path))


def ssh_host_key_options():
    """ssh/rsync command line options that pin host keys the same way."""
    return [
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f"UserKnownHostsFile={ensure_known_hosts_file()}",
    ]
