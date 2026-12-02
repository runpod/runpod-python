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

import contextlib
import os
import sys
import tempfile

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
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=_DIR_MODE, exist_ok=True)
    # O_CREAT with an explicit mode avoids a window where a new file is
    # world-readable. Neither call changes paths that already exist (other
    # CLI commands create ~/.runpod with the default mode), so restrict both.
    os.close(os.open(path, os.O_CREAT | os.O_APPEND, _FILE_MODE))
    os.chmod(directory, _DIR_MODE)
    os.chmod(path, _FILE_MODE)
    return path


@contextlib.contextmanager
def store_lock(path):
    """Hold an exclusive lock on the store across processes.

    The lock lives on a sidecar file so the store itself can be replaced by
    rename while the lock is held. Blocks until the lock is free.
    """
    fd = os.open(f"{path}.lock", os.O_CREAT | os.O_RDWR, _FILE_MODE)
    try:
        _lock(fd)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


if sys.platform == "win32":  # pragma: no cover - CI runs on Linux
    import msvcrt

    def _lock(fd):
        # LK_LOCK retries for about 10 seconds before raising OSError.
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)

    def _unlock(fd):
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(fd):
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _unlock(fd):
        fcntl.flock(fd, fcntl.LOCK_UN)


def _save_atomically(host_keys, path):
    """Write host keys to a private temp file, then rename it over path.

    A reader never sees a half-written file, and a crash mid-write leaves
    the previous file in place.
    """
    fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".known_hosts.")
    os.close(fd)
    try:
        host_keys.save(tmp_path)
        os.replace(tmp_path, path)
    except BaseException:
        os.unlink(tmp_path)
        raise


class TrustOnFirstUsePolicy(paramiko.MissingHostKeyPolicy):
    """Record unknown host keys. Changed keys never reach this policy.

    paramiko only calls a policy when the host has no stored key; a stored
    key that does not match raises BadHostKeyException on its own.
    """

    def __init__(self, path):
        self.path = path

    def missing_host_key(self, client, hostname, key):
        # Another CLI process may have pinned this host after our client
        # loaded the file. Re-read, check and save under the store lock so
        # that key is never replaced and concurrent pins are never lost.
        with store_lock(self.path):
            stored = paramiko.HostKeys(self.path)
            pinned = (stored.lookup(hostname) or {}).get(key.get_name())
            if pinned is not None and pinned != key:
                raise paramiko.BadHostKeyException(hostname, key, pinned)

            stored.add(hostname, key.get_name(), key)
            _save_atomically(stored, self.path)
        client.get_host_keys().add(hostname, key.get_name(), key)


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
