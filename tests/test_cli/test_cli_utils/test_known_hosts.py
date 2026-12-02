"""Host key persistence: trust on first use, reject changed keys."""

import os
import socket
import stat
import threading

import paramiko
import pytest

from runpod.cli.utils import rp_known_hosts


class _AcceptAllServer(paramiko.ServerInterface):
    """Minimal SSH server that accepts any password."""

    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED


@pytest.fixture
def ssh_server():
    """Factory that starts a throwaway SSH server with a given host key."""
    listeners = {}

    def start(host_key, port=0):
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(1)
        listeners[sock.getsockname()[1]] = sock

        def serve():
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            transport = paramiko.Transport(conn)
            transport.add_server_key(host_key)
            try:
                transport.start_server(server=_AcceptAllServer())
                transport.accept(5)
            except (paramiko.SSHException, EOFError, OSError):
                # The client hung up early (e.g. it rejected the host key);
                # that outcome is what the test asserts, not a server error.
                return

        threading.Thread(target=serve, daemon=True).start()
        return sock.getsockname()[1]

    start.stop = lambda port: listeners.pop(port).close()
    yield start
    for sock in listeners.values():
        sock.close()


def _connect(port):
    client = paramiko.SSHClient()
    rp_known_hosts.apply_host_key_policy(client)
    try:
        client.connect(
            "127.0.0.1",
            port=port,
            username="root",
            password="x",
            allow_agent=False,
            look_for_keys=False,
            timeout=5,
            banner_timeout=5,
            auth_timeout=5,
        )
    finally:
        client.close()


def test_unknown_host_key_is_saved_on_first_use(ssh_server, isolated_known_hosts):
    key = paramiko.ECDSAKey.generate()
    _connect(ssh_server(key))

    saved = paramiko.HostKeys(isolated_known_hosts)
    assert len(saved) == 1
    (hostname,) = saved.keys()
    assert saved[hostname][key.get_name()] == key


def test_known_host_with_same_key_connects_again(ssh_server, isolated_known_hosts):
    key = paramiko.ECDSAKey.generate()
    _connect(ssh_server(key))
    _connect(ssh_server(key))


def test_changed_host_key_is_rejected_and_not_overwritten(
    ssh_server, isolated_known_hosts
):
    original = paramiko.ECDSAKey.generate()
    port = ssh_server(original)
    _connect(port)
    ssh_server.stop(port)

    # same host:port now presents a different key (MITM or rebuilt host)
    ssh_server(paramiko.ECDSAKey.generate(), port=port)
    with pytest.raises(paramiko.BadHostKeyException):
        _connect(port)

    saved = paramiko.HostKeys(isolated_known_hosts)
    assert len(saved) == 1
    (hostname,) = saved.keys()
    assert saved[hostname][original.get_name()] == original


def test_known_hosts_file_and_directory_are_private(ssh_server, isolated_known_hosts):
    _connect(ssh_server(paramiko.ECDSAKey.generate()))

    file_mode = stat.S_IMODE(os.stat(isolated_known_hosts).st_mode)
    dir_mode = stat.S_IMODE(os.stat(os.path.dirname(isolated_known_hosts)).st_mode)
    assert file_mode == 0o600
    assert dir_mode == 0o700


def test_existing_permissive_paths_are_made_private(isolated_known_hosts):
    directory = os.path.dirname(isolated_known_hosts)
    os.makedirs(directory, mode=0o750)
    os.chmod(directory, 0o750)
    with open(isolated_known_hosts, "w", encoding="utf-8"):
        pass
    os.chmod(isolated_known_hosts, 0o640)

    rp_known_hosts.ensure_known_hosts_file()

    assert stat.S_IMODE(os.stat(isolated_known_hosts).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700


def test_key_saved_by_another_process_is_not_overwritten(isolated_known_hosts):
    """Two CLIs can load an empty store and then meet different keys."""
    rp_known_hosts.ensure_known_hosts_file()
    first, second = paramiko.ECDSAKey.generate(), paramiko.ECDSAKey.generate()
    hostname = "[127.0.0.1]:2222"

    stale = paramiko.SSHClient()
    stale.load_host_keys(isolated_known_hosts)

    other = paramiko.SSHClient()
    other.load_host_keys(isolated_known_hosts)
    rp_known_hosts.TrustOnFirstUsePolicy(isolated_known_hosts).missing_host_key(
        other, hostname, first
    )

    with pytest.raises(paramiko.BadHostKeyException):
        rp_known_hosts.TrustOnFirstUsePolicy(isolated_known_hosts).missing_host_key(
            stale, hostname, second
        )

    saved = paramiko.HostKeys(isolated_known_hosts)
    assert saved[hostname][first.get_name()] == first


def test_entries_saved_by_another_process_are_kept(isolated_known_hosts):
    rp_known_hosts.ensure_known_hosts_file()
    stale = paramiko.SSHClient()
    stale.load_host_keys(isolated_known_hosts)

    other = paramiko.SSHClient()
    other.load_host_keys(isolated_known_hosts)
    rp_known_hosts.TrustOnFirstUsePolicy(isolated_known_hosts).missing_host_key(
        other, "[127.0.0.1]:1111", paramiko.ECDSAKey.generate()
    )
    rp_known_hosts.TrustOnFirstUsePolicy(isolated_known_hosts).missing_host_key(
        stale, "[127.0.0.1]:2222", paramiko.ECDSAKey.generate()
    )

    saved = paramiko.HostKeys(isolated_known_hosts)
    assert set(saved.keys()) == {"[127.0.0.1]:1111", "[127.0.0.1]:2222"}


def test_pinning_waits_for_another_process_holding_the_store(isolated_known_hosts):
    """Re-read, conflict check and save happen under the store lock."""
    rp_known_hosts.ensure_known_hosts_file()
    hostname = "[127.0.0.1]:2222"
    key = paramiko.ECDSAKey.generate()
    client = paramiko.SSHClient()
    client.load_host_keys(isolated_known_hosts)
    policy = rp_known_hosts.TrustOnFirstUsePolicy(isolated_known_hosts)

    with rp_known_hosts.store_lock(isolated_known_hosts):
        pinning = threading.Thread(
            target=policy.missing_host_key, args=(client, hostname, key)
        )
        pinning.start()
        pinning.join(0.5)
        assert pinning.is_alive(), "pinned without taking the store lock"
        assert len(paramiko.HostKeys(isolated_known_hosts)) == 0

    pinning.join(5)
    assert not pinning.is_alive()
    assert paramiko.HostKeys(isolated_known_hosts)[hostname][key.get_name()] == key
