import collections
import errno
import json
import os
import shutil
import subprocess
import tarfile
import threading
import time

import pytest

import runpod.serverless.utils.rp_volume_cache as vcmod

VolumeCache = vcmod.VolumeCache
MIB = 1024 * 1024


@pytest.fixture(autouse=True)
def _reset_pending():
    vcmod._reset_pending_for_test()
    yield
    vcmod._join_pending_syncs()
    vcmod._reset_pending_for_test()


def _mk_cache_with_volume(tmp_path, namespace="ep1"):
    cache = tmp_path / "cache"
    cache.mkdir()
    vol = tmp_path / "volume"
    vol.mkdir()
    vc = VolumeCache([str(cache)], namespace=namespace, volume_path=str(vol))
    return vc, cache, vol


# --------------------------------------------------------------------------- #
# available
# --------------------------------------------------------------------------- #


def test_unavailable_when_volume_dir_missing(tmp_path):
    vc = VolumeCache(
        [str(tmp_path / "cache")],
        namespace="ep1",
        volume_path=str(tmp_path / "no-volume"),
    )
    assert vc.available is False


def test_unavailable_without_namespace(tmp_path, monkeypatch):
    monkeypatch.delenv("RUNPOD_ENDPOINT_ID", raising=False)
    vol = tmp_path / "volume"
    vol.mkdir()
    vc = VolumeCache([str(tmp_path / "cache")], volume_path=str(vol))
    assert vc.available is False


def test_available_when_volume_present_and_namespace_set(tmp_path):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    assert vc.available is True


def test_namespace_defaults_to_endpoint_id(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNPOD_ENDPOINT_ID", "endpoint-xyz")
    vol = tmp_path / "volume"
    vol.mkdir()
    vc = VolumeCache([str(tmp_path / "cache")], volume_path=str(vol))
    assert vc._mirror_root == os.path.join(str(vol), ".cache", "endpoint-xyz")


# --------------------------------------------------------------------------- #
# namespace validation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("bad_namespace", ["../evil", "a/b", "/etc", "..", "a\\b", "."])
def test_namespace_rejects_unsafe_values(tmp_path, bad_namespace):
    vol = tmp_path / "volume"
    vol.mkdir()
    with pytest.raises(ValueError):
        VolumeCache(
            [str(tmp_path / "cache")], namespace=bad_namespace, volume_path=str(vol)
        )


def test_namespace_accepts_normal_value(tmp_path):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path, namespace="ep1")
    assert vc._namespace == "ep1"


def test_scalar_dirs_path_is_treated_as_single_dir(tmp_path):
    # A bare string/Path must be one directory, not iterated character-by-character
    # (which would put "/" and other roots into _dirs).
    vol = tmp_path / "volume"
    vol.mkdir()
    cache = tmp_path / "cache"
    expected = [os.path.realpath(str(cache))]

    vc_str = VolumeCache(str(cache), namespace="ep1", volume_path=str(vol))
    assert vc_str._dirs == expected

    vc_path = VolumeCache(cache, namespace="ep1", volume_path=str(vol))  # os.PathLike
    assert vc_path._dirs == expected

    vc_list = VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol))
    assert vc_list._dirs == expected  # list input still works


def test_bytes_dirs_are_normalized_to_text(tmp_path):
    # A bytes path must be decoded to text; otherwise os.walk yields bytes
    # names and _is_safe_dest compares bytes against str prefixes, raising a
    # TypeError that best-effort mode would silently swallow.
    vol = tmp_path / "volume"
    vol.mkdir()
    cache = tmp_path / "cache"
    expected = [os.path.realpath(str(cache))]

    vc_bytes = VolumeCache(str(cache).encode(), namespace="ep1", volume_path=str(vol))
    assert vc_bytes._dirs == expected
    assert all(isinstance(d, str) for d in vc_bytes._dirs)


def test_bytes_volume_path_is_normalized_to_text(tmp_path):
    # A bytes volume_path must be decoded to text, mirroring the dirs handling;
    # otherwise _mirror_root's os.path.join mixes bytes and str and raises a
    # TypeError that best-effort mode silently swallows, disabling the cache.
    vol = tmp_path / "volume"
    vol.mkdir()
    vc = VolumeCache(
        [str(tmp_path / "cache")], namespace="ep1", volume_path=str(vol).encode()
    )
    assert isinstance(vc._volume_path, str)
    assert vc._mirror_root == os.path.join(str(vol), ".cache", "ep1")


@pytest.mark.parametrize("bad", [0, -1, -8])
def test_max_workers_rejects_non_positive(tmp_path, bad):
    # A non-positive max_workers is a caller bug: ThreadPoolExecutor would raise
    # ValueError mid-sync, which best-effort mode swallows and silently disables
    # syncing. Fail loud at construction instead (like the namespace check).
    vol = tmp_path / "volume"
    vol.mkdir()
    with pytest.raises(ValueError):
        VolumeCache(
            [str(tmp_path / "cache")],
            namespace="ep1",
            volume_path=str(vol),
            max_workers=bad,
        )


# --------------------------------------------------------------------------- #
# sync -> hydrate round trip
# --------------------------------------------------------------------------- #


def test_sync_then_hydrate_round_trip(tmp_path):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    (cache / "model.bin").write_text("weights")

    vc.sync(background=False)
    (cache / "model.bin").unlink()

    fresh = VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol))
    copied = fresh.hydrate()

    assert copied == 1
    assert (cache / "model.bin").read_text() == "weights"


def test_sync_is_idempotent_on_unchanged_file(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    (cache / "model.bin").write_text("weights")

    assert vc.sync(background=False) is None
    first_copied = vc._do_sync()
    assert first_copied == 0  # already synced above; nothing new to copy


def test_sync_recopies_modified_file(tmp_path):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    f = cache / "model.bin"
    f.write_text("v1")
    vc.sync(background=False)

    time.sleep(0.01)
    f.write_text("v2-longer")
    os.utime(f, (time.time() + 10, time.time() + 10))
    assert vc._do_sync() == 1  # one changed small file repacked

    f.unlink()
    fresh = VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol))
    fresh.hydrate()
    assert f.read_text() == "v2-longer"


def test_hydrate_skips_unchanged_after_first_hydrate(tmp_path):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    (cache / "model.bin").write_text("weights")
    vc.sync(background=False)
    (cache / "model.bin").unlink()

    fresh = VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol))
    assert fresh.hydrate() == 1
    assert fresh.hydrate() == 0  # already up to date


def test_hydrate_does_not_overwrite_newer_container_file(tmp_path):
    # Same size, later mtime: _needs_copy must key off mtime here since size
    # alone can't distinguish the versions.
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    f = cache / "model.bin"
    f.write_text("weightsA")
    vc.sync(background=False)

    # Container file is newer than the mirror copy (same size).
    f.write_text("weightsB")
    os.utime(f, (time.time() + 100, time.time() + 100))

    fresh = VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol))
    fresh.hydrate()
    assert f.read_text() == "weightsB"


# --------------------------------------------------------------------------- #
# exclusions
# --------------------------------------------------------------------------- #


def test_sync_skips_excluded_paths(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    (cache / "refs").mkdir()
    (cache / "refs" / "main").write_text("ref")
    (cache / "locked.lock").write_text("lock")

    copied = vc._do_sync()
    assert copied == 0


def test_sync_skips_symlink_source(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    real = cache / "real.bin"
    real.write_text("real-data")
    link = cache / "link.bin"
    try:
        link.symlink_to(real)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported on this platform")

    copied = vc._do_sync()
    assert copied == 1  # only real.bin, not the symlink

    manifest = vc._read_manifest()
    manifest_paths = [e["path"] for e in manifest["small"] + manifest["big"]]
    assert str(link) not in manifest_paths


# --------------------------------------------------------------------------- #
# hydrate destination safety
# --------------------------------------------------------------------------- #


def test_hydrate_skips_unsafe_destination(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    os.makedirs(vc._big_root, exist_ok=True)
    # craft a manifest whose big entry maps outside the configured dirs
    escape = str(tmp_path / "outside" / "evil.txt")
    big_src = os.path.join(vc._big_root, os.path.relpath(escape, "/"))
    os.makedirs(os.path.dirname(big_src), exist_ok=True)
    with open(big_src, "w") as fh:
        fh.write("malicious")
    vc._write_manifest([], [{"path": escape, "size": 9, "mtime": 1.0}])
    assert vc.hydrate() == 0
    assert not os.path.exists(escape)


def test_within_confines_source_to_base(tmp_path):
    # Defense-in-depth: the big-bucket source must resolve inside big/.
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    base = vc._big_root
    assert vc._within(base, os.path.join(base, "root/.cache/x")) is True
    assert vc._within(base, base) is True
    assert vc._within(base, os.path.join(base, "..", "escape.txt")) is False
    assert vc._within(base, "/etc/passwd") is False


def test_hydrate_no_manifest_is_noop(tmp_path):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    os.makedirs(vc._mirror_root, exist_ok=True)
    assert vc._do_hydrate() == 0


def test_hydrate_restores_big_and_small(tmp_path):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    (cache / "tiny.bin").write_bytes(b"s" * 100)
    (cache / "weights.bin").write_bytes(b"w" * (256 * 1024 + 5))
    vc.sync(background=False)
    (cache / "tiny.bin").unlink()
    (cache / "weights.bin").unlink()

    fresh = VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol))
    assert fresh.hydrate() == 2
    assert (cache / "tiny.bin").read_bytes() == b"s" * 100
    assert (cache / "weights.bin").read_bytes() == b"w" * (256 * 1024 + 5)


# --------------------------------------------------------------------------- #
# context manager
# --------------------------------------------------------------------------- #


def test_context_manager_hydrates_on_enter_and_syncs_on_exit(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    (cache / "model.bin").write_text("weights")

    with vc as ctx:
        assert ctx is vc

    vcmod._join_pending_syncs()

    m = vc._read_manifest()
    assert [e["path"] for e in m["small"]] == [str(cache / "model.bin")]


def test_context_manager_does_not_suppress_exceptions(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    (cache / "model.bin").write_text("weights")

    raised = False
    try:
        with vc:
            raise ValueError("boom")
    except ValueError:
        raised = True
    assert raised

    vcmod._join_pending_syncs()
    m = vc._read_manifest()
    assert [e["path"] for e in m["small"]] == [str(cache / "model.bin")]


# --------------------------------------------------------------------------- #
# best-effort
# --------------------------------------------------------------------------- #


def test_best_effort_swallows_sync_failure_inline(tmp_path, monkeypatch):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)

    def boom():
        raise RuntimeError("disk exploded")

    monkeypatch.setattr(vc, "_do_sync", boom)
    vc.sync(background=False)  # must not raise


def test_best_effort_false_reraises_inline(tmp_path, monkeypatch):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    vc._best_effort = False

    def boom():
        raise RuntimeError("disk exploded")

    monkeypatch.setattr(vc, "_do_sync", boom)
    with pytest.raises(RuntimeError):
        vc.sync(background=False)


def test_best_effort_swallows_sync_failure_background(tmp_path, monkeypatch):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)

    def boom():
        raise RuntimeError("disk exploded")

    monkeypatch.setattr(vc, "_do_sync", boom)
    vc.sync(background=True)
    vcmod._join_pending_syncs()  # must not raise / must not crash the thread


# --------------------------------------------------------------------------- #
# unavailable no-ops
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# low-level helper edge cases (coverage of defensive branches)
# --------------------------------------------------------------------------- #


def test_iter_files_swallows_islink_oserror(tmp_path, monkeypatch):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    (cache / "f.bin").write_text("data")

    def flaky_islink(path):
        raise OSError("boom")

    monkeypatch.setattr(os.path, "islink", flaky_islink)
    assert list(vc._iter_files(str(cache))) == []


def test_needs_copy_false_when_src_missing(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    assert vc._needs_copy(str(cache / "missing.bin"), str(cache / "dst.bin")) is False


def test_do_sync_skips_missing_dirs(tmp_path):
    vol = tmp_path / "volume"
    vol.mkdir()
    vc = VolumeCache(
        [str(tmp_path / "does-not-exist")], namespace="ep1", volume_path=str(vol)
    )
    assert vc._do_sync() == 0


def test_copy_file_returns_false_and_cleans_tmp_on_failure(tmp_path, monkeypatch):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    src = cache / "f.bin"
    src.write_text("data")
    dst = cache / "dst.bin"

    def flaky_copyfile(_src, _dst, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copyfile", flaky_copyfile)
    assert vc._copy_file(str(src), str(dst)) is False
    assert not os.path.exists(str(dst) + ".rpvc.tmp")


def test_copy_failure_is_logged_as_warning(tmp_path, monkeypatch):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    src = cache / "f.bin"
    src.write_text("data")
    warnings = []

    def flaky_copyfile(_src, _dst, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copyfile", flaky_copyfile)
    monkeypatch.setattr(vcmod.log, "warn", lambda msg, *_a, **_kw: warnings.append(msg))
    vc._copy_file(str(src), str(cache / "dst.bin"))

    assert any("f.bin" in w and "disk full" in w for w in warnings)


def test_copy_file_preserves_mtime_and_mode(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    src = cache / "run.sh"
    src.write_text("#!/bin/sh\n")
    os.chmod(src, 0o700)
    os.utime(src, (1_000_000_000, 1_000_000_000))
    dst = cache / "copy.sh"

    assert vc._copy_file(str(src), str(dst)) is True
    assert os.stat(dst).st_mtime == 1_000_000_000
    assert os.stat(dst).st_mode & 0o777 == 0o700


def _deny_metadata_ops(monkeypatch):
    """Simulate a FUSE object store (such as Global Store) that rejects chmod/utime."""

    def deny(*_args, **_kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "chmod", deny)
    monkeypatch.setattr(os, "utime", deny)


def _deny_metadata_ops_under(monkeypatch, root):
    """Like _deny_metadata_ops, but only for paths on the volume; local disk behaves normally."""
    root = str(root)
    real_chmod, real_utime = os.chmod, os.utime

    def guarded(real):
        def call(path, *args, **kwargs):
            if str(path).startswith(root):
                raise PermissionError(errno.EPERM, "Operation not permitted")
            return real(path, *args, **kwargs)

        return call

    monkeypatch.setattr(os, "chmod", guarded(real_chmod))
    monkeypatch.setattr(os, "utime", guarded(real_utime))


def _big_payload(fill):
    return bytes([fill]) * (vcmod._SMALL_FILE_THRESHOLD + 1)


def _set_mtime(path, mtime):
    os.utime(path, (mtime, mtime))


def test_sync_recopies_same_size_update_when_volume_rejects_utime(
    tmp_path, monkeypatch
):
    # The mirror copy carries its copy time, not the source's mtime. A same-size
    # update with an mtime between the original and that copy time must still
    # be detected, via the manifest's recorded source metadata.
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    f = cache / "model.safetensors"
    now = time.time()
    f.write_bytes(_big_payload(1))
    _set_mtime(f, now - 1000)
    _deny_metadata_ops_under(monkeypatch, vol)
    vc.sync(background=False)

    f.write_bytes(_big_payload(2))
    _set_mtime(f, now - 500)
    vc.sync(background=False)
    f.unlink()
    VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol)).hydrate()

    assert f.read_bytes() == _big_payload(2)


def test_sync_never_mirrors_old_bytes_under_new_mtime(tmp_path, monkeypatch):
    # A same-size source write landing between the byte copy and the metadata
    # stamp must not leave the mirror holding the old bytes under the new
    # mtime. If it did, the next sync would see a size+mtime match, call the
    # mirror current, and a cold hydrate would restore the stale bytes.
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    f = cache / "model.safetensors"
    now = time.time()
    f.write_bytes(_big_payload(1))
    _set_mtime(f, now - 1000)
    real_copy_metadata = vcmod._copy_metadata
    calls = []

    def write_before_metadata(src, dst, *args, **kwargs):
        if not calls:
            f.write_bytes(_big_payload(2))
            _set_mtime(f, now - 500)
        calls.append(src)
        return real_copy_metadata(src, dst, *args, **kwargs)

    monkeypatch.setattr(vcmod, "_copy_metadata", write_before_metadata)
    vc.sync(background=False)
    vc.sync(background=False)
    f.unlink()
    VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol)).hydrate()

    assert f.read_bytes() == _big_payload(2)


def test_hydrate_keeps_newer_local_file_when_volume_rejects_utime(
    tmp_path, monkeypatch
):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    f = cache / "model.safetensors"
    now = time.time()
    f.write_bytes(_big_payload(1))
    _set_mtime(f, now - 1000)
    _deny_metadata_ops_under(monkeypatch, vol)
    vc.sync(background=False)

    # Newer than the synced source, older than the mirror's copy-time mtime.
    f.write_bytes(_big_payload(2))
    _set_mtime(f, now - 500)
    VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol)).hydrate()

    assert f.read_bytes() == _big_payload(2)


def test_sync_needs_copy_ignores_source_older_than_manifest(tmp_path):
    # Container -> mirror sync must only recopy when the source is NEWER than the
    # metadata the mirror was last made from. A source whose mtime is older than
    # the manifest entry (a stale worker, or a sibling that downloaded identical
    # bytes at a different time) must not trigger a rewrite: recopying there
    # churns every big file across workers and can clobber newer mirror bytes.
    src = tmp_path / "src.bin"
    dst = tmp_path / "dst.bin"
    payload = b"x" * 1024
    src.write_bytes(payload)
    dst.write_bytes(payload)  # same size, so the size early-return does not fire
    mid = time.time() - 1000
    prior = {"size": len(payload), "mtime": mid}

    _set_mtime(src, mid - 100)  # source older than the manifest record
    assert VolumeCache._sync_needs_copy(str(src), str(dst), prior) is False

    _set_mtime(src, mid + 100)  # source newer: a genuine update still copies
    assert VolumeCache._sync_needs_copy(str(src), str(dst), prior) is True

    # A size change relative to the manifest always recopies, regardless of mtime.
    _set_mtime(src, mid - 100)
    assert (
        VolumeCache._sync_needs_copy(
            str(src), str(dst), {"size": len(payload) + 1, "mtime": mid}
        )
        is True
    )


def test_hydrate_restores_source_mtime_so_next_sync_is_noop(tmp_path, monkeypatch):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    f = cache / "model.safetensors"
    f.write_bytes(_big_payload(1))
    _set_mtime(f, time.time() - 1000)
    source_mtime = os.stat(f).st_mtime
    _deny_metadata_ops_under(monkeypatch, vol)
    vc.sync(background=False)
    f.unlink()

    fresh = VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol))
    assert fresh.hydrate() == 1
    assert abs(os.stat(f).st_mtime - source_mtime) < 1e-3

    copies = []
    real_copy = fresh._copy_file
    monkeypatch.setattr(
        fresh,
        "_copy_file",
        lambda src, dst, **kw: copies.append(src) or real_copy(src, dst, **kw),
    )
    fresh.sync(background=False)
    assert copies == []


def test_sync_recopies_when_mirror_file_is_missing(tmp_path):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    f = cache / "model.safetensors"
    f.write_bytes(_big_payload(1))
    vc.sync(background=False)
    mirrored = vol / ".cache" / "ep1" / "big" / os.path.relpath(str(f), "/")
    mirrored.unlink()

    vc.sync(background=False)

    assert mirrored.read_bytes() == _big_payload(1)


def test_big_file_round_trips_when_volume_rejects_metadata_ops(tmp_path, monkeypatch):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    payload = os.urandom(vcmod._SMALL_FILE_THRESHOLD + 1)
    (cache / "model.safetensors").write_bytes(payload)
    _deny_metadata_ops(monkeypatch)

    vc.sync(background=False)
    (cache / "model.safetensors").unlink()
    restored = VolumeCache(
        [str(cache)], namespace="ep1", volume_path=str(vol)
    ).hydrate()

    assert restored == 1
    assert (cache / "model.safetensors").read_bytes() == payload


def test_sync_converges_when_volume_rejects_metadata_ops(tmp_path, monkeypatch):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    (cache / "model.safetensors").write_bytes(
        os.urandom(vcmod._SMALL_FILE_THRESHOLD + 1)
    )
    _deny_metadata_ops(monkeypatch)
    vc.sync(background=False)

    copies = []
    real_copy = vc._copy_file
    monkeypatch.setattr(
        vc,
        "_copy_file",
        lambda src, dst, **kw: copies.append(src) or real_copy(src, dst, **kw),
    )
    vc.sync(background=False)

    assert copies == []


def test_join_pending_syncs_swallows_join_exception():
    class FlakyThread:
        def join(self):
            raise RuntimeError("join blew up")

    vcmod._pending_syncs.append(FlakyThread())
    vcmod._join_pending_syncs()  # must not raise
    assert vcmod._pending_syncs == []


def test_hydrate_noop_when_unavailable(tmp_path):
    vc = VolumeCache(
        [str(tmp_path / "cache")],
        namespace="ep1",
        volume_path=str(tmp_path / "missing"),
    )
    assert vc.hydrate() == 0


def test_sync_noop_when_unavailable(tmp_path):
    vc = VolumeCache(
        [str(tmp_path / "cache")],
        namespace="ep1",
        volume_path=str(tmp_path / "missing"),
    )
    assert vc.sync(background=False) is None


# --------------------------------------------------------------------------- #
# manifest and metadata
# --------------------------------------------------------------------------- #


def test_manifest_round_trip(tmp_path):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    os.makedirs(vc._mirror_root, exist_ok=True)
    small = [{"path": "/a", "size": 1, "mtime": 100.0}]
    big = [{"path": "/b", "size": 999999, "mtime": 200.0}]
    vc._write_manifest(small, big)
    m = vc._read_manifest()
    assert m["version"] == 1 and m["threshold"] == 256 * 1024
    assert m["small"] == small and m["big"] == big


def test_read_manifest_none_when_absent(tmp_path):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    assert vc._read_manifest() is None


def test_read_manifest_none_when_corrupt(tmp_path):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    os.makedirs(vc._mirror_root, exist_ok=True)
    with open(vc._manifest_path, "w") as fh:
        fh.write("{not json")
    assert vc._read_manifest() is None


def test_read_manifest_none_when_valid_json_not_object(tmp_path):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    os.makedirs(vc._mirror_root, exist_ok=True)
    with open(vc._manifest_path, "w") as fh:
        fh.write("42")
    assert vc._read_manifest() is None


def test_read_manifest_none_when_unknown_version(tmp_path):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    os.makedirs(vc._mirror_root, exist_ok=True)
    with open(vc._manifest_path, "w") as fh:
        json.dump({"version": vcmod._FORMAT_VERSION + 1, "small": [], "big": []}, fh)
    assert vc._read_manifest() is None


def test_meta_satisfied_by_local(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    f = cache / "m.bin"
    f.write_bytes(b"1234")
    st = os.stat(str(f))
    assert (
        vc._meta_satisfied_by_local({"path": str(f), "size": 4, "mtime": st.st_mtime})
        is True
    )
    # older manifest mtime -> local (newer/equal) still satisfies
    assert (
        vc._meta_satisfied_by_local(
            {"path": str(f), "size": 4, "mtime": st.st_mtime - 100}
        )
        is True
    )
    # size mismatch -> not satisfied
    assert (
        vc._meta_satisfied_by_local({"path": str(f), "size": 5, "mtime": st.st_mtime})
        is False
    )
    # missing local -> not satisfied
    assert (
        vc._meta_satisfied_by_local(
            {"path": str(cache / "gone"), "size": 1, "mtime": 1.0}
        )
        is False
    )


def test_changed_vs_manifest(tmp_path):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    manifest = {"small": [{"path": "/a", "size": 1, "mtime": 100.0}], "big": []}
    metas = [
        {"path": "/a", "size": 1, "mtime": 100.0},  # unchanged
        {"path": "/c", "size": 2, "mtime": 100.0},  # new
    ]
    changed = vc._changed_vs_manifest(metas, manifest, "small")
    assert [m["path"] for m in changed] == ["/c"]


# --------------------------------------------------------------------------- #
# exports
# --------------------------------------------------------------------------- #


def test_volumecache_exported_from_serverless():
    from runpod import serverless as sls
    from runpod.serverless import utils as sls_utils

    assert sls.VolumeCache is sls_utils.VolumeCache
    assert "VolumeCache" in sls.__all__


# --------------------------------------------------------------------------- #
# size partition and packed format
# --------------------------------------------------------------------------- #


def test_partition_splits_at_threshold(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    small = cache / "small.bin"
    small.write_bytes(b"x" * (256 * 1024 - 1))
    exact = cache / "exact.bin"
    exact.write_bytes(b"x" * (256 * 1024))  # >= threshold -> big
    big = cache / "big.bin"
    big.write_bytes(b"x" * (256 * 1024 + 1))
    s, b = vc._partition([str(small), str(exact), str(big)])
    assert s == [str(small)]
    assert sorted(b) == sorted([str(exact), str(big)])


def test_partition_drops_unstatable(tmp_path):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    s, b = vc._partition([str(tmp_path / "gone.bin")])
    assert s == [] and b == []


def test_default_max_workers_is_positive(tmp_path):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    assert isinstance(vc._max_workers, int) and vc._max_workers >= 1


def test_mirror_layout_paths(tmp_path):
    vc, _cache, vol = _mk_cache_with_volume(tmp_path)
    assert vc._manifest_path == os.path.join(vc._mirror_root, "manifest.json")
    assert vc._small_archive_path == os.path.join(vc._mirror_root, "small.tar")
    assert vc._big_root == os.path.join(vc._mirror_root, "big")


# --------------------------------------------------------------------------- #
# v2 review fixes
# --------------------------------------------------------------------------- #


def test_iter_files_skips_inflight_temp_files(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    (cache / "model.bin").write_text("real")
    (cache / "model.bin.12345.67890.rpvc.tmp").write_text("partial")
    assert vc._do_sync() == 1  # only model.bin
    m = vc._read_manifest()
    packed = [e["path"] for e in m["small"]] + [e["path"] for e in m["big"]]
    assert str(cache / "model.bin") in packed
    assert str(cache / "model.bin.12345.67890.rpvc.tmp") not in packed


def test_sync_writes_manifest_and_archive_for_small(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    (cache / "tiny.bin").write_bytes(b"x" * 100)
    vc._do_sync()
    assert os.path.exists(vc._manifest_path)
    assert os.path.exists(vc._small_archive_path)
    m = vc._read_manifest()
    assert [e["path"] for e in m["small"]] == [str(cache / "tiny.bin")]


def test_sync_big_file_is_unpacked_and_incremental(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    big = cache / "weights.bin"
    big.write_bytes(b"x" * (256 * 1024 + 10))
    assert vc._do_sync() == 1
    assert os.path.exists(os.path.join(vc._big_root, os.path.relpath(str(big), "/")))
    assert vc._do_sync() == 0  # unchanged -> no recopy, no repack


def test_sync_reclassifies_small_as_big_without_tar(tmp_path, monkeypatch):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    (cache / "tiny.bin").write_bytes(b"x" * 100)
    monkeypatch.setattr(vc, "_tar_binary", lambda: None)
    monkeypatch.setattr(
        tarfile, "open", lambda *a, **k: (_ for _ in ()).throw(OSError("no tar"))
    )
    assert vc._do_sync() == 1
    m = vc._read_manifest()
    assert m["small"] == []  # nothing packed
    assert [e["path"] for e in m["big"]] == [
        str(cache / "tiny.bin")
    ]  # unpacked instead
    assert not os.path.exists(vc._small_archive_path)


def test_hydrate_ignores_stale_archive_after_reclassify(tmp_path, monkeypatch):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    tiny = cache / "tiny.bin"
    tiny.write_bytes(b"v1" * 10)

    vc.sync(background=False)
    assert os.path.exists(vc._small_archive_path)
    manifest = vc._read_manifest()
    assert [e["path"] for e in manifest["small"]] == [str(tiny)]

    # Modify the file, then force sync #2's pack to fail so it reclassifies
    # the file as big -- the stale small.tar must not survive this.
    tiny.write_bytes(b"v2-longer-content")
    monkeypatch.setattr(vc, "_tar_binary", lambda: None)
    monkeypatch.setattr(
        tarfile, "open", lambda *a, **k: (_ for _ in ()).throw(OSError("no tar"))
    )
    vc._do_sync()

    manifest = vc._read_manifest()
    assert manifest["small"] == []
    assert not os.path.exists(vc._small_archive_path)

    # Read normally (unpatched) from here on.
    tiny.unlink()
    fresh = VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol))
    fresh.hydrate()

    assert tiny.read_bytes() == b"v2-longer-content"


def test_hydrate_does_not_resurrect_deleted_small_file(tmp_path):
    # A small file deleted locally while other small files remain must be
    # repacked out of small.tar; _changed_vs_manifest reports only
    # additions/modifications, so without a deletion check the stale archive
    # would resurrect the file on a later hydrate.
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    a = cache / "a.bin"
    b = cache / "b.bin"
    a.write_bytes(b"aaa")
    b.write_bytes(b"bbb")
    vc.sync(background=False)
    assert sorted(e["path"] for e in vc._read_manifest()["small"]) == sorted(
        [str(a), str(b)]
    )

    # Delete b; re-sync. a is unchanged, but the small set shrank -> repack.
    b.unlink()
    vc._do_sync()
    assert [e["path"] for e in vc._read_manifest()["small"]] == [str(a)]
    with tarfile.open(vc._small_archive_path) as tf:
        assert os.path.relpath(str(b), "/") not in tf.getnames()

    # Fresh cold worker: both gone locally. Hydrate restores a, never b.
    a.unlink()
    fresh = VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol))
    fresh.hydrate()
    assert a.read_bytes() == b"aaa"
    assert not b.exists()


def test_sync_omits_big_file_from_manifest_when_copy_fails(tmp_path, monkeypatch):
    # The manifest is the "mirror is complete" marker. A big file whose copy to
    # the volume fails (disk full / transient error) must NOT be recorded in the
    # manifest; otherwise a later cold hydrate trusts the manifest and restores
    # the stale volume bytes as if current (or silently skips a missing file).
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    good = cache / "good.bin"
    bad = cache / "bad.bin"
    big = b"x" * (vcmod._SMALL_FILE_THRESHOLD + 10)
    good.write_bytes(big)
    bad.write_bytes(b"stale-v1" + big)

    # First sync mirrors both files to the volume successfully.
    vc.sync(background=False)
    assert sorted(e["path"] for e in vc._read_manifest()["big"]) == sorted(
        [str(good), str(bad)]
    )

    # Grow bad so _needs_copy detects the change (size differs); on the next
    # sync force only its copy to fail. good is unchanged and stays mirrored.
    bad.write_bytes(b"new-v2" + big + b"-and-then-some-extra-bytes")
    real_copy_file = vc._copy_file

    def flaky_copy(src, dst, **kwargs):
        if src == str(bad):
            return False  # simulate a failed overwrite (leaves stale v1 on volume)
        return real_copy_file(src, dst, **kwargs)

    monkeypatch.setattr(vc, "_copy_file", flaky_copy)
    vc._do_sync()

    # bad's failed copy must be absent from the manifest; good stays.
    big_paths = [e["path"] for e in vc._read_manifest()["big"]]
    assert str(good) in big_paths
    assert str(bad) not in big_paths

    # Cold worker: both gone locally. Hydrate must restore good but never
    # resurrect the stale v1 bytes for bad.
    good.unlink()
    bad.unlink()
    fresh = VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol))
    fresh.hydrate()
    assert good.read_bytes() == big
    assert not bad.exists()


def test_join_pending_syncs_bounded_by_timeout(monkeypatch):
    vcmod._reset_pending_for_test()
    monkeypatch.setattr(vcmod, "_JOIN_TIMEOUT_SECONDS", 0.05)
    started = threading.Event()
    release = threading.Event()

    def slow():
        started.set()
        release.wait(5)

    t = threading.Thread(target=slow, daemon=True)
    vcmod._register_pending(t)
    t.start()
    started.wait(1)
    # Must return promptly despite the thread still running (bounded join).
    vcmod._join_pending_syncs()
    release.set()
    vcmod._reset_pending_for_test()


# --------------------------------------------------------------------------- #
# pack small
# --------------------------------------------------------------------------- #


def _rel(p):
    return os.path.relpath(p, "/")


def test_pack_small_with_binary_round_trips(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    os.makedirs(vc._mirror_root, exist_ok=True)
    (cache / "a.txt").write_text("aaa")
    (cache / "sub").mkdir()
    (cache / "sub" / "b.txt").write_text("bbb")
    files = [str(cache / "a.txt"), str(cache / "sub" / "b.txt")]
    assert vc._pack_small(files) is True
    with tarfile.open(vc._small_archive_path) as tf:
        names = set(tf.getnames())
    assert _rel(files[0]) in names and _rel(files[1]) in names


def test_pack_small_falls_back_to_tarfile(tmp_path, monkeypatch):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    os.makedirs(vc._mirror_root, exist_ok=True)
    (cache / "a.txt").write_text("aaa")
    monkeypatch.setattr(vc, "_tar_binary", lambda: None)
    assert vc._pack_small([str(cache / "a.txt")]) is True
    with tarfile.open(vc._small_archive_path) as tf:
        assert _rel(str(cache / "a.txt")) in tf.getnames()


def test_pack_small_atomic_no_partial_on_failure(tmp_path, monkeypatch):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    os.makedirs(vc._mirror_root, exist_ok=True)
    (cache / "a.txt").write_text("aaa")
    monkeypatch.setattr(vc, "_tar_binary", lambda: None)

    def boom(*a, **k):
        raise OSError("no space")

    monkeypatch.setattr(tarfile, "open", boom)
    assert vc._pack_small([str(cache / "a.txt")]) is False
    assert not os.path.exists(vc._small_archive_path)  # atomic: no partial archive


def test_pack_small_subprocess_tar_failure_leaves_no_partial(tmp_path, monkeypatch):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    os.makedirs(vc._mirror_root, exist_ok=True)
    (cache / "a.txt").write_text("aaa")
    # Force the subprocess-tar branch, then fail the subprocess call itself.
    monkeypatch.setattr(vc, "_tar_binary", lambda: "/usr/bin/tar")

    def boom(*a, **k):
        raise subprocess.CalledProcessError(1, "tar")

    monkeypatch.setattr(subprocess, "run", boom)
    assert vc._pack_small([str(cache / "a.txt")]) is False
    assert not os.path.exists(vc._small_archive_path)  # atomic: no partial archive
    # No leftover .list temp file in the mirror root.
    assert not any(name.endswith(".list") for name in os.listdir(vc._mirror_root))


# --------------------------------------------------------------------------- #
# extract small
# --------------------------------------------------------------------------- #


def test_extract_small_restores_files(tmp_path, monkeypatch):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    monkeypatch.setattr(
        vc, "_tar_binary", lambda: None
    )  # deterministic pure-Python tarfile pack
    os.makedirs(vc._mirror_root, exist_ok=True)
    (cache / "a.txt").write_text("hello")
    vc._pack_small([str(cache / "a.txt")])
    (cache / "a.txt").unlink()
    assert vc._extract_small() == 1
    assert (cache / "a.txt").read_text() == "hello"


def test_extract_small_skips_unsafe_member(tmp_path, monkeypatch):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    monkeypatch.setattr(
        vc, "_tar_binary", lambda: None
    )  # deterministic pure-Python tarfile pack
    os.makedirs(vc._mirror_root, exist_ok=True)
    outside = tmp_path / "outside" / "evil.txt"
    outside.parent.mkdir()
    outside.write_text("malicious")
    vc._pack_small([str(outside)])  # archive contains an escaping path
    outside.unlink()
    assert vc._extract_small() == 0  # refused by _is_safe_dest
    assert not outside.exists()


def test_extract_small_incremental_skips_satisfied(tmp_path, monkeypatch):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    monkeypatch.setattr(
        vc, "_tar_binary", lambda: None
    )  # deterministic pure-Python tarfile pack
    os.makedirs(vc._mirror_root, exist_ok=True)
    (cache / "a.txt").write_text("hello")
    vc._pack_small([str(cache / "a.txt")])
    # local file already present and current -> nothing to extract
    assert vc._extract_small() == 0


def test_extract_small_zero_when_archive_missing(tmp_path):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    os.makedirs(vc._mirror_root, exist_ok=True)
    assert vc._extract_small() == 0


def test_extract_small_never_raises_when_getmembers_raises(tmp_path, monkeypatch):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    monkeypatch.setattr(
        vc, "_tar_binary", lambda: None
    )  # deterministic pure-Python tarfile pack
    os.makedirs(vc._mirror_root, exist_ok=True)
    (cache / "a.txt").write_text("hello")
    vc._pack_small([str(cache / "a.txt")])

    # tarfile.open() succeeds (archive exists and opens fine), but the inner
    # tf.getmembers() call raises tarfile.TarError. This exercises the inner
    # guard in _extract_small, distinct from the outer open()-time guard.
    class FakeTarFile:
        def getmembers(self):
            raise tarfile.TarError("corrupt member table")

        def close(self):
            pass

    monkeypatch.setattr(tarfile, "open", lambda *a, **k: FakeTarFile())
    assert vc._extract_small() == 0


def test_extract_small_skips_non_file_members(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    os.makedirs(vc._mirror_root, exist_ok=True)
    (cache / "sub").mkdir()
    (cache / "sub" / "a.txt").write_text("hello")
    # Build the archive by hand so it contains a real directory member
    # alongside the file member; _extract_small must skip the directory
    # (member.isfile() is False) without raising.
    with tarfile.open(vc._small_archive_path, "w") as tf:
        tf.add(str(cache / "sub"), arcname=_rel(str(cache / "sub")), recursive=False)
        tf.add(str(cache / "sub" / "a.txt"), arcname=_rel(str(cache / "sub" / "a.txt")))
    (cache / "sub" / "a.txt").unlink()
    assert vc._extract_small() == 1
    assert (cache / "sub" / "a.txt").read_text() == "hello"


# --------------------------------------------------------------------------- #
# copy_parallel (Task 5)
# --------------------------------------------------------------------------- #


def test_copy_parallel_copies_needed_only(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    src1 = cache / "s1"
    src1.write_text("one")
    src2 = cache / "s2"
    src2.write_text("two")
    dst1 = tmp_path / "d1"
    dst2 = tmp_path / "d2"
    # pre-satisfy dst1 so it is skipped
    shutil.copy2(str(src1), str(dst1))
    copied, current = vc._copy_parallel(
        [(str(src1), str(dst1)), (str(src2), str(dst2))]
    )
    assert copied == {str(src2)}  # only the missing dst was transferred
    assert current == {str(src1)}  # already-current source reported as mirrored
    assert dst2.read_text() == "two"


def test_copy_parallel_empty_is_zero(tmp_path):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    assert vc._copy_parallel([]) == (set(), set())


# --------------------------------------------------------------------------- #
# range-parallel hydrate
# --------------------------------------------------------------------------- #

_CHUNK = 64 * 1024


def _synced_big_files(tmp_path, monkeypatch, names, size=None):
    """Sync big files to the volume, delete them locally; return (cache, vol, payloads)."""
    monkeypatch.setattr(vcmod, "_RANGE_RETRY_BASE_SECONDS", 0)
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    size = size or vcmod._SMALL_FILE_THRESHOLD * 3 + 123  # not a multiple of the chunk
    payloads = {}
    for name in names:
        payloads[name] = os.urandom(size)
        (cache / name).write_bytes(payloads[name])
    vc.sync(background=False)
    for name in names:
        (cache / name).unlink()
    return cache, vol, payloads


def _hydrating_cache(cache, vol, **kwargs):
    kwargs.setdefault("hydrate_chunk_size", _CHUNK)
    return VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol), **kwargs)


def _fail_pread_on(monkeypatch, marker, err, times=None):
    """Make os.pread raise OSError(err) for fds of files whose path contains marker."""
    real_open, real_pread = os.open, os.pread
    marked, calls = set(), []

    def tracking_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if marker in str(path) and not flags & os.O_WRONLY:
            marked.add(fd)
        else:
            marked.discard(fd)
        return fd

    def flaky_pread(fd, n, off):
        if fd in marked and (times is None or len(calls) < times):
            calls.append(off)
            raise OSError(err, os.strerror(err))
        return real_pread(fd, n, off)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "pread", flaky_pread)
    return calls


def test_hydrate_copies_big_file_in_ranges(tmp_path, monkeypatch):
    cache, vol, payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )
    ranges = []
    real_copy_range = vcmod._copy_range
    monkeypatch.setattr(
        vcmod, "_copy_range", lambda *a: ranges.append(a[2:4]) or real_copy_range(*a)
    )

    restored = _hydrating_cache(cache, vol).hydrate()

    size = len(payloads["model.safetensors"])
    assert restored == 1
    assert (cache / "model.safetensors").read_bytes() == payloads["model.safetensors"]
    assert sorted(ranges) == [
        (off, min(_CHUNK, size - off)) for off in range(0, size, _CHUNK)
    ]


def test_hydrate_interleaves_ranges_across_files(tmp_path, monkeypatch):
    # Concurrent readers must spread over every file: on an object-store mount,
    # parallel reads of one sequential stream don't add up.
    cache, vol, _payloads = _synced_big_files(tmp_path, monkeypatch, ["a.bin", "b.bin"])
    order = []
    real_copy_range = vcmod._copy_range
    monkeypatch.setattr(
        vcmod,
        "_copy_range",
        lambda src, *a: order.append(os.path.basename(src)) or real_copy_range(src, *a),
    )

    _hydrating_cache(cache, vol, hydrate_workers=1).hydrate()

    assert order[:4] == ["a.bin", "b.bin", "a.bin", "b.bin"]


def test_hydrate_retries_transient_range_errors(tmp_path, monkeypatch):
    cache, vol, payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )
    failures = _fail_pread_on(monkeypatch, "/big/", errno.ENOMEM, times=3)

    restored = _hydrating_cache(cache, vol).hydrate()

    assert len(failures) == 3
    assert restored == 1
    assert (cache / "model.safetensors").read_bytes() == payloads["model.safetensors"]


def test_hydrate_does_not_retry_non_transient_errors(tmp_path, monkeypatch):
    cache, vol, _payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )
    failures = _fail_pread_on(monkeypatch, "/big/", errno.EACCES)

    restored = _hydrating_cache(cache, vol, hydrate_workers=1).hydrate()

    assert restored == 0
    assert (
        len(failures) == 1
    )  # first failure aborts the file; its other ranges are skipped


def test_hydrate_gives_up_after_max_range_attempts(tmp_path, monkeypatch):
    cache, vol, _payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )
    failures = _fail_pread_on(monkeypatch, "/big/", errno.EIO)

    restored = _hydrating_cache(cache, vol, hydrate_workers=1).hydrate()

    assert restored == 0
    assert len(failures) == vcmod._RANGE_MAX_ATTEMPTS


def test_hydrate_skips_only_the_failing_file(tmp_path, monkeypatch):
    cache, vol, payloads = _synced_big_files(
        tmp_path, monkeypatch, ["bad.bin", "good.bin"]
    )
    _fail_pread_on(monkeypatch, "bad.bin", errno.EIO)

    restored = _hydrating_cache(cache, vol).hydrate()

    assert restored == 1
    assert (cache / "good.bin").read_bytes() == payloads["good.bin"]
    assert not (cache / "bad.bin").exists()
    assert [p for p in os.listdir(cache) if p.endswith(".rpvc.tmp")] == []


def test_hydrate_failure_leaves_existing_local_file_untouched(tmp_path, monkeypatch):
    cache, vol, _payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )
    stale = cache / "model.safetensors"
    stale.write_bytes(b"older local bytes")
    _set_mtime(stale, 1_000_000_000)
    _fail_pread_on(monkeypatch, "/big/", errno.EIO)

    assert _hydrating_cache(cache, vol).hydrate() == 0
    assert stale.read_bytes() == b"older local bytes"


def test_hydrate_treats_short_read_as_failure(tmp_path, monkeypatch):
    # A mirror file truncated after the manifest was written must not be
    # restored as a zero-padded copy of the expected size.
    cache, vol, _payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )
    mirrored = (
        vol
        / ".cache"
        / "ep1"
        / "big"
        / os.path.relpath(str(cache / "model.safetensors"), "/")
    )
    with open(mirrored, "r+b") as fh:
        fh.truncate(_CHUNK + 1)

    assert _hydrating_cache(cache, vol).hydrate() == 0
    assert not (cache / "model.safetensors").exists()


@pytest.mark.parametrize("arg", ["hydrate_workers", "hydrate_chunk_size"])
@pytest.mark.parametrize("bad", [0, -1])
def test_hydrate_tuning_rejects_non_positive(tmp_path, arg, bad):
    vol = tmp_path / "volume"
    vol.mkdir()
    with pytest.raises(ValueError):
        VolumeCache(
            [str(tmp_path / "cache")],
            namespace="ep1",
            volume_path=str(vol),
            **{arg: bad},
        )


@pytest.mark.parametrize(
    "arg", ["max_workers", "hydrate_workers", "hydrate_chunk_size"]
)
@pytest.mark.parametrize("bad", [8388608.0, 2.5, True, "64"])
def test_tuning_rejects_non_integer(tmp_path, arg, bad):
    # A float chunk passes a `< 1` check but fails in range() mid-hydrate, after
    # temp files exist; reject it at construction instead.
    vol = tmp_path / "volume"
    vol.mkdir()
    with pytest.raises(ValueError):
        VolumeCache(
            [str(tmp_path / "cache")],
            namespace="ep1",
            volume_path=str(vol),
            **{arg: bad},
        )


def test_hydrate_rejects_source_replaced_between_ranges(tmp_path, monkeypatch):
    # A concurrent sync() atomically replaces the mirror file. Ranges read from
    # two generations would assemble a mixed file of the right size; hydrate must
    # give that file up instead of publishing it.
    cache, vol, payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )
    mirrored = (
        vol
        / ".cache"
        / "ep1"
        / "big"
        / os.path.relpath(str(cache / "model.safetensors"), "/")
    )
    replacement = mirrored.with_name("replacement")
    replacement.write_bytes(os.urandom(len(payloads["model.safetensors"])))
    # Identity is size + mtime, so force a distinct mtime instead of relying on timestamp granularity.
    st = mirrored.stat()
    os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    real_copy_range = vcmod._copy_range
    calls = []

    def copy_then_replace(*args):
        real_copy_range(*args)
        calls.append(args)
        if len(calls) == 1:
            os.replace(replacement, mirrored)

    monkeypatch.setattr(vcmod, "_copy_range", copy_then_replace)

    restored = _hydrating_cache(cache, vol, hydrate_workers=1).hydrate()

    assert restored == 0
    assert not (cache / "model.safetensors").exists()
    assert [p for p in os.listdir(cache) if p.endswith(".rpvc.tmp")] == []


def test_hydrate_rejects_source_whose_size_differs_from_manifest(tmp_path, monkeypatch):
    # A sync that replaced the mirror file after hydrate read the manifest would
    # otherwise have only the manifest's (older, shorter) length copied out of
    # the newer file, publishing a truncated model with no error.
    cache, vol, payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )
    mirrored = (
        vol
        / ".cache"
        / "ep1"
        / "big"
        / os.path.relpath(str(cache / "model.safetensors"), "/")
    )
    mirrored.write_bytes(os.urandom(len(payloads["model.safetensors"]) + _CHUNK))

    restored = _hydrating_cache(cache, vol).hydrate()

    assert restored == 0
    assert not (cache / "model.safetensors").exists()
    assert [p for p in os.listdir(cache) if p.endswith(".rpvc.tmp")] == []


def test_hydrate_unexpected_error_stops_ranges_and_cleans_temps(tmp_path, monkeypatch):
    # A non-OSError escaping a range (e.g. MemoryError) aborts the hydrate; the
    # remaining ranges must not keep running, and no full-size temp may linger.
    cache, vol, _payloads = _synced_big_files(tmp_path, monkeypatch, ["a.bin", "b.bin"])
    calls = []

    def boom(*args):
        calls.append(args)
        raise RuntimeError("boom")

    monkeypatch.setattr(vcmod, "_copy_range", boom)

    restored = _hydrating_cache(cache, vol, hydrate_workers=2).hydrate()

    assert restored == 0
    assert len(calls) <= 2
    assert [p for p in os.listdir(cache) if p.endswith(".rpvc.tmp")] == []


def test_hydrate_bounds_outstanding_range_tasks(tmp_path, monkeypatch):
    # Scheduling must stay O(workers), not O(total bytes / chunk): a large
    # tree with a small chunk would otherwise queue millions of futures.
    cache, vol, payloads = _synced_big_files(tmp_path, monkeypatch, ["a.bin", "b.bin"])
    submitted = []

    class CountingPool(vcmod.ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            submitted.append(args)
            return super().submit(*args, **kwargs)

    monkeypatch.setattr(vcmod, "ThreadPoolExecutor", CountingPool)

    restored = _hydrating_cache(cache, vol, hydrate_workers=2).hydrate()

    assert restored == 2
    assert len(submitted) <= 2
    for name, payload in payloads.items():
        assert (cache / name).read_bytes() == payload


def test_hydrate_tuning_defaults(tmp_path):
    # 8 x 64 MiB: ~2.8x faster than 64 x 8 MiB on network volumes and no slower
    # on Global Store, at the same 512 MiB in flight.
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    assert vc._hydrate_workers == 8
    assert vc._hydrate_chunk_size == 64 * MIB


@pytest.mark.parametrize(
    ("workers", "chunk"),
    [(4, 64 * MIB), (16, 32 * MIB), (32, 16 * MIB), (64, 8 * MIB)],
)
def test_default_hydrate_chunk_keeps_bytes_in_flight_bounded(tmp_path, workers, chunk):
    # geesefs fails reads with ENOMEM much past ~1 GiB in flight, so a larger
    # pool must get smaller default ranges, capped at 64 MiB for small pools.
    vol = tmp_path / "volume"
    vol.mkdir()
    vc = VolumeCache(
        [str(tmp_path / "cache")],
        namespace="ep1",
        volume_path=str(vol),
        hydrate_workers=workers,
    )
    assert vc._hydrate_chunk_size == chunk
    assert vc._hydrate_workers * vc._hydrate_chunk_size <= 512 * MIB


def test_default_hydrate_chunk_follows_explicit_max_workers(tmp_path):
    vol = tmp_path / "volume"
    vol.mkdir()
    vc = VolumeCache(
        [str(tmp_path / "cache")], namespace="ep1", volume_path=str(vol), max_workers=32
    )
    assert vc._hydrate_workers == 32
    assert vc._hydrate_chunk_size == 16 * MIB


def test_explicit_hydrate_chunk_size_is_not_rescaled(tmp_path):
    vol = tmp_path / "volume"
    vol.mkdir()
    vc = VolumeCache(
        [str(tmp_path / "cache")],
        namespace="ep1",
        volume_path=str(vol),
        hydrate_workers=32,
        hydrate_chunk_size=32 * MIB,
    )
    assert vc._hydrate_chunk_size == 32 * MIB


def test_hydrate_skips_file_when_local_temp_cannot_be_created(tmp_path, monkeypatch):
    cache, vol, _payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )

    def no_space(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "makedirs", no_space)

    assert _hydrating_cache(cache, vol).hydrate() == 0
    assert os.listdir(cache) == []


def test_hydrate_cleans_temp_when_rename_fails(tmp_path, monkeypatch):
    cache, vol, _payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )

    def busy(*_args, **_kwargs):
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(os, "replace", busy)

    assert _hydrating_cache(cache, vol).hydrate() == 0
    assert os.listdir(cache) == []


def test_hydrate_workers_follow_explicit_max_workers(tmp_path):
    # Before range-parallel hydrate, max_workers sized the hydrate pool too. A
    # caller who set it low to keep hydrate light must not silently get 64.
    vol = tmp_path / "volume"
    vol.mkdir()
    vc = VolumeCache(
        [str(tmp_path / "cache")], namespace="ep1", volume_path=str(vol), max_workers=4
    )
    assert vc._hydrate_workers == 4


def test_explicit_hydrate_workers_override_max_workers(tmp_path):
    vol = tmp_path / "volume"
    vol.mkdir()
    vc = VolumeCache(
        [str(tmp_path / "cache")],
        namespace="ep1",
        volume_path=str(vol),
        max_workers=4,
        hydrate_workers=16,
    )
    assert vc._hydrate_workers == 16


def test_range_retry_jitters_backoff(monkeypatch):
    # Ranges failing together under load must not all retry at the same instant.
    delays = []
    monkeypatch.setattr(vcmod.time, "sleep", delays.append)

    def flaky():
        failures = iter([True])

        def fn():
            if next(failures, False):
                raise OSError(errno.EIO, "Input/output error")

        return fn

    for _ in range(20):
        vcmod._with_range_retry(flaky())

    assert all(0 <= d <= vcmod._RANGE_RETRY_BASE_SECONDS for d in delays)
    assert len(set(delays)) > 1


def test_run_bounded_stops_workers_when_wait_is_interrupted(monkeypatch):
    # Ctrl-C lands in the main thread while it waits on the pool. The workers
    # must stop taking items instead of draining every remaining range.
    import concurrent.futures

    real_result = concurrent.futures.Future.result
    interrupted = []

    def interrupting_result(self, *args, **kwargs):
        if not interrupted:
            interrupted.append(True)
            raise KeyboardInterrupt
        return real_result(self, *args, **kwargs)

    monkeypatch.setattr(concurrent.futures.Future, "result", interrupting_result)
    processed = []

    def slow(item):
        time.sleep(0.002)
        processed.append(item)

    with pytest.raises(KeyboardInterrupt):
        vcmod._run_bounded(range(2000), slow, workers=2)

    assert len(processed) < 100


def _leftover_temps(root):
    return [
        os.path.join(d, n)
        for d, _s, files in os.walk(root)
        for n in files
        if n.endswith(".rpvc.tmp")
    ]


def _interrupt_on_call(n, real):
    calls = []

    def wrapper(*args, **kwargs):
        calls.append(True)
        if len(calls) == n:
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    return wrapper


def test_hydrate_interrupted_during_preparation_leaves_no_temps(tmp_path, monkeypatch):
    # Temps are pre-sized to the full file, so one left behind by Ctrl-C while
    # later files are still being prepared can hold gigabytes.
    cache, vol, _payloads = _synced_big_files(
        tmp_path, monkeypatch, ["a.safetensors", "b.safetensors"]
    )
    # _file_identity's second call is the second file's preparation, after the
    # first file's temp exists.
    monkeypatch.setattr(
        vcmod, "_file_identity", _interrupt_on_call(2, vcmod._file_identity)
    )

    with pytest.raises(KeyboardInterrupt):
        _hydrating_cache(cache, vol).hydrate()

    assert _leftover_temps(cache) == []


def test_hydrate_interrupted_during_finalization_leaves_no_temps(tmp_path, monkeypatch):
    # A temp interrupted between its last range and the rename is a fully
    # copied file that nothing will ever publish or reuse.
    cache, vol, _payloads = _synced_big_files(
        tmp_path, monkeypatch, ["a.safetensors", "b.safetensors"]
    )
    monkeypatch.setattr(
        vcmod, "_copy_metadata", _interrupt_on_call(1, vcmod._copy_metadata)
    )

    with pytest.raises(KeyboardInterrupt):
        _hydrating_cache(cache, vol).hydrate()

    assert _leftover_temps(cache) == []


# --------------------------------------------------------------------------- #
# hydrate retry instrumentation and metadata EPERM logging
# --------------------------------------------------------------------------- #


def _capture_logs(monkeypatch):
    """Record (level, message) for every VolumeCache log call."""
    records = []
    for level in ("debug", "info", "warn"):
        monkeypatch.setattr(
            vcmod.log,
            level,
            lambda msg, *_a, _lvl=level, **_kw: records.append((_lvl, msg)),
        )
    return records


def _messages(records, level, needle):
    return [msg for lvl, msg in records if lvl == level and needle in msg]


def _summary(records):
    (line,) = _messages(records, "info", "hydrated")
    return line


def _fail_pread_n_times(monkeypatch, marker, err, times, per_range=None):
    """Thread-safe: raise OSError(err) from the first ``times`` preads of marked files.

    ``per_range`` caps the failures injected into any single (file, offset)
    range. Without a cap, one range can absorb enough of the shared budget to
    exhaust its retries, depending on thread scheduling.
    """
    real_open, real_pread = os.open, os.pread
    lock = threading.Lock()
    marked, failures = {}, []
    per_key = collections.Counter()

    def tracking_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        with lock:
            if marker in str(path) and not flags & os.O_WRONLY:
                marked[fd] = str(path)
            else:
                marked.pop(fd, None)
        return fd

    def flaky_pread(fd, n, off):
        with lock:
            key = (marked.get(fd), off)
            fail = (
                fd in marked
                and len(failures) < times
                and (per_range is None or per_key[key] < per_range)
            )
            if fail:
                failures.append(off)
                per_key[key] += 1
        if fail:
            raise OSError(err, os.strerror(err))
        return real_pread(fd, n, off)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "pread", flaky_pread)
    return failures


def test_hydrate_logs_each_range_retry_at_debug(tmp_path, monkeypatch):
    cache, vol, _payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )
    _fail_pread_n_times(monkeypatch, "/big/", errno.ENOMEM, times=3)
    records = _capture_logs(monkeypatch)

    assert _hydrating_cache(cache, vol, hydrate_workers=1).hydrate() == 1

    retries = _messages(records, "debug", "retrying")
    assert len(retries) == 3
    for attempt, msg in enumerate(retries, start=1):
        assert "ENOMEM" in msg
        assert f"attempt {attempt}/{vcmod._RANGE_MAX_ATTEMPTS}" in msg
        assert "model.safetensors" in msg
        assert "offset 0" in msg


def test_hydrate_summary_reports_retry_and_given_up_counts(tmp_path, monkeypatch):
    cache, vol, _payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )
    _fail_pread_n_times(monkeypatch, "/big/", errno.EAGAIN, times=2)
    records = _capture_logs(monkeypatch)

    assert _hydrating_cache(cache, vol).hydrate() == 1

    summary = _summary(records)
    assert "range retries: 2" in summary
    assert "ranges given up: 0" in summary


def test_hydrate_summary_reports_zero_counters_when_clean(tmp_path, monkeypatch):
    cache, vol, _payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )
    records = _capture_logs(monkeypatch)

    assert _hydrating_cache(cache, vol).hydrate() == 1

    summary = _summary(records)
    assert "range retries: 0" in summary
    assert "ranges given up: 0" in summary
    assert _messages(records, "warn", "retr") == []


def test_hydrate_counts_ranges_given_up_when_retries_exhausted(tmp_path, monkeypatch):
    cache, vol, _payloads = _synced_big_files(tmp_path, monkeypatch, ["a.bin", "b.bin"])
    _fail_pread_on(monkeypatch, "/big/", errno.EIO)  # every read fails, forever
    records = _capture_logs(monkeypatch)

    assert _hydrating_cache(cache, vol, hydrate_workers=1).hydrate() == 0

    # One range per file exhausts its attempts; the file's other ranges are
    # skipped, not given up. The summary still appears when nothing restored.
    summary = _summary(records)
    assert "ranges given up: 2" in summary
    assert f"range retries: {2 * (vcmod._RANGE_MAX_ATTEMPTS - 1)}" in summary


def test_hydrate_counts_non_retryable_failure_as_given_up(tmp_path, monkeypatch):
    cache, vol, _payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )
    _fail_pread_on(monkeypatch, "/big/", errno.EACCES)
    records = _capture_logs(monkeypatch)

    assert _hydrating_cache(cache, vol, hydrate_workers=1).hydrate() == 0

    summary = _summary(records)
    assert "range retries: 0" in summary
    assert "ranges given up: 1" in summary


def test_hydrate_counts_a_failed_file_once_under_concurrent_ranges(
    tmp_path, monkeypatch
):
    # Several ranges of one file can be in flight when the first range fails.
    # The file is given up once; the other in-flight ranges must not each add
    # to the counter. A barrier holds every range past the already-failed
    # guard before any raises, so a per-range count is exposed deterministically.
    ranges = 4
    cache, vol, _payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"], size=_CHUNK * ranges
    )
    gate = threading.Barrier(ranges)

    def fail_together(*_a):
        gate.wait()
        raise OSError(errno.EACCES, os.strerror(errno.EACCES))

    monkeypatch.setattr(vcmod, "_copy_range", fail_together)
    records = _capture_logs(monkeypatch)

    assert _hydrating_cache(cache, vol, hydrate_workers=ranges).hydrate() == 0

    assert "ranges given up: 1" in _summary(records)


@pytest.mark.parametrize(("failures", "warned"), [(3, False), (4, True), (6, True)])
def test_hydrate_warns_once_when_retries_exceed_threshold(
    tmp_path, monkeypatch, failures, warned
):
    cache, vol, _payloads = _synced_big_files(tmp_path, monkeypatch, ["a.bin", "b.bin"])
    monkeypatch.setattr(vcmod, "_HYDRATE_RETRY_WARN_THRESHOLD", 3)
    _fail_pread_n_times(monkeypatch, "/big/", errno.ENOMEM, times=failures)
    records = _capture_logs(monkeypatch)

    assert _hydrating_cache(cache, vol, hydrate_workers=1).hydrate() == 2

    warnings = _messages(records, "warn", "range retries")
    assert len(warnings) == (1 if warned else 0)


def test_hydrate_retry_counters_are_exact_under_concurrent_ranges(
    tmp_path, monkeypatch
):
    names = [f"shard-{i}.bin" for i in range(6)]
    cache, vol, payloads = _synced_big_files(
        tmp_path, monkeypatch, names, size=_CHUNK * 8
    )
    # Each range fails fewer times than it has attempts, so every range
    # eventually succeeds and every failure is a counted retry, whatever the
    # thread scheduling.
    failures = _fail_pread_n_times(
        monkeypatch,
        "/big/",
        errno.ENOMEM,
        times=40,
        per_range=vcmod._RANGE_MAX_ATTEMPTS - 1,
    )
    records = _capture_logs(monkeypatch)

    restored = _hydrating_cache(cache, vol, hydrate_workers=16).hydrate()

    assert restored == len(names)
    for name, payload in payloads.items():
        assert (cache / name).read_bytes() == payload
    assert len(failures) == 40
    summary = _summary(records)
    assert "range retries: 40" in summary
    assert "ranges given up: 0" in summary
    assert len(_messages(records, "debug", "retrying")) == 40


def test_hydrate_survives_failing_retry_instrumentation(tmp_path, monkeypatch):
    cache, vol, payloads = _synced_big_files(
        tmp_path, monkeypatch, ["model.safetensors"]
    )
    _fail_pread_n_times(monkeypatch, "/big/", errno.ENOMEM, times=2)

    def broken_debug(*_a, **_kw):
        raise RuntimeError("log sink down")

    monkeypatch.setattr(vcmod.log, "debug", broken_debug)

    assert _hydrating_cache(cache, vol, best_effort=False).hydrate() == 1
    assert (cache / "model.safetensors").read_bytes() == payloads["model.safetensors"]


def test_sync_logs_metadata_eperm_once_and_stops_retrying(tmp_path, monkeypatch):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    vc._max_workers = 1  # exact syscall counts; serialize the sync pool
    for i in range(5):
        (cache / f"shard-{i}.bin").write_bytes(_big_payload(i))
    attempts = []
    real_chmod, real_utime = os.chmod, os.utime

    def deny_on_volume(real, name):
        def call(path, *args, **kwargs):
            if str(path).startswith(str(vol)):
                attempts.append(name)
                raise PermissionError(errno.EPERM, "Operation not permitted")
            return real(path, *args, **kwargs)

        return call

    monkeypatch.setattr(os, "chmod", deny_on_volume(real_chmod, "chmod"))
    monkeypatch.setattr(os, "utime", deny_on_volume(real_utime, "utime"))
    records = _capture_logs(monkeypatch)

    vc.sync(background=False)

    assert len(_messages(records, "debug", "EPERM")) == 1
    assert _messages(records, "debug", "kept") == []  # no per-file metadata lines
    assert attempts.count("utime") == 1
    assert attempts.count("chmod") <= 1
    assert (
        len(json.loads((vol / ".cache" / "ep1" / "manifest.json").read_text())["big"])
        == 5
    )


def test_sync_still_logs_non_eperm_metadata_errors_per_file(tmp_path, monkeypatch):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    for i in range(3):
        (cache / f"shard-{i}.bin").write_bytes(_big_payload(i))
    real_utime = os.utime

    def flaky_utime(path, *args, **kwargs):
        if str(path).startswith(str(vol)):
            raise OSError(errno.EIO, "Input/output error")
        return real_utime(path, *args, **kwargs)

    monkeypatch.setattr(os, "utime", flaky_utime)
    records = _capture_logs(monkeypatch)

    vc.sync(background=False)

    assert len(_messages(records, "debug", "kept copy-time mtime")) == 3


def test_each_sync_detects_metadata_eperm_afresh(tmp_path, monkeypatch):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    (cache / "a.bin").write_bytes(_big_payload(1))
    _deny_metadata_ops_under(monkeypatch, vol)
    records = _capture_logs(monkeypatch)
    vc.sync(background=False)
    (cache / "b.bin").write_bytes(_big_payload(2))

    vc.sync(background=False)

    assert len(_messages(records, "debug", "EPERM")) == 2


def test_sync_keeps_mtime_on_every_file_when_only_chmod_is_denied(
    tmp_path, monkeypatch
):
    # A volume that accepts utime but rejects chmod: every file still gets its
    # mtime restored, the chmod rejection is logged once, and later files skip
    # only the chmod. A chmod EPERM must not stop the manifest mtime being
    # restored on later files, or they keep copy-time mtimes and churn syncs.
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    vc._max_workers = 1  # exact syscall counts; serialize the sync pool
    for i in range(3):
        (cache / f"shard-{i}.bin").write_bytes(_big_payload(i))
    chmods, utimes = [], []
    real_chmod, real_utime = os.chmod, os.utime

    def deny_chmod(path, *args, **kwargs):
        if str(path).startswith(str(vol)):
            chmods.append(path)
            raise PermissionError(errno.EPERM, "Operation not permitted")
        return real_chmod(path, *args, **kwargs)

    def track_utime(path, *args, **kwargs):
        if str(path).startswith(str(vol)):
            utimes.append(path)
        return real_utime(path, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", deny_chmod)
    monkeypatch.setattr(os, "utime", track_utime)
    records = _capture_logs(monkeypatch)

    vc.sync(background=False)

    assert len(chmods) == 1  # chmod denied once, then skipped for later files
    assert len(utimes) == 3  # mtime still restored on every file
    assert len(_messages(records, "debug", "EPERM")) == 1
    assert (
        len(json.loads((vol / ".cache" / "ep1" / "manifest.json").read_text())["big"])
        == 3
    )


# --------------------------------------------------------------------------- #
# manifest integrity: changed-during-copy files, atomic small extract, fsync
# --------------------------------------------------------------------------- #


def _manifest_big_paths(vc):
    return {e["path"] for e in vc._read_manifest()["big"]}


def test_sync_does_not_record_big_file_modified_during_copy(tmp_path, monkeypatch):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    big = cache / "model.bin"
    big.write_bytes(_big_payload(1))
    original_copy = VolumeCache._copy_file

    def copy_then_modify_source(self, src, dst, **kwargs):
        ok = original_copy(self, src, dst, **kwargs)
        # The writer touches the source after the mirror copy captured v1.
        big.write_bytes(_big_payload(2) + b"more")
        _set_mtime(big, time.time() + 10)
        return ok

    monkeypatch.setattr(VolumeCache, "_copy_file", copy_then_modify_source)
    vc.sync(background=False)

    # The mirror holds v1 but the source is v2: the manifest must not claim
    # the mirror is current for the new stat.
    assert str(big) not in _manifest_big_paths(vc)

    monkeypatch.setattr(VolumeCache, "_copy_file", original_copy)
    vc.sync(background=False)
    assert str(big) in _manifest_big_paths(vc)

    big.unlink()
    fresh = VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol))
    fresh.hydrate()
    assert big.read_bytes() == _big_payload(2) + b"more"


def test_sync_records_pre_copy_stat_for_big_file(tmp_path):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    big = cache / "model.bin"
    big.write_bytes(_big_payload(1))
    _set_mtime(big, 1_700_000_000)

    vc.sync(background=False)

    (entry,) = vc._read_manifest()["big"]
    assert entry["size"] == len(_big_payload(1))
    assert entry["mtime"] == 1_700_000_000


def _stale_small_file_setup(tmp_path):
    """A synced small file whose local copy is stale (older, different size)."""
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    small = cache / "config.json"
    small.write_text("new-content-from-volume")
    vc.sync(background=False)
    small.write_text("old")
    _set_mtime(small, 1_000_000)
    fresh = VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol))
    return fresh, small


def test_small_extract_replaces_file_atomically(tmp_path):
    fresh, small = _stale_small_file_setup(tmp_path)

    with open(small, "rb") as reader:  # a concurrent reader of the old file
        assert fresh.hydrate() == 1
        assert reader.read() == b"old"  # never sees a truncated/partial file

    assert small.read_text() == "new-content-from-volume"


def test_small_extract_failure_keeps_old_file_and_leaves_no_tmp(tmp_path, monkeypatch):
    fresh, small = _stale_small_file_setup(tmp_path)

    def failing_replace(src, dst):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", failing_replace)
    assert fresh.hydrate() == 0

    assert small.read_text() == "old"
    assert [p.name for p in small.parent.iterdir()] == ["config.json"]


def test_small_extract_does_not_follow_symlink_at_tmp_path(tmp_path):
    fresh, small = _stale_small_file_setup(tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched")
    os.symlink(victim, vcmod._tmp_path(str(small)))

    assert fresh.hydrate() == 0

    assert victim.read_text() == "untouched"
    assert small.read_text() == "old"


def test_small_extract_preserves_mtime(tmp_path):
    vc, cache, vol = _mk_cache_with_volume(tmp_path)
    small = cache / "config.json"
    small.write_text("v1")
    _set_mtime(small, 1_700_000_000)
    vc.sync(background=False)
    small.unlink()

    VolumeCache([str(cache)], namespace="ep1", volume_path=str(vol)).hydrate()

    assert int(small.stat().st_mtime) == 1_700_000_000


def test_manifest_write_is_fsynced_before_rename(tmp_path, monkeypatch):
    vc, cache, _vol = _mk_cache_with_volume(tmp_path)
    events = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(
        os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd))[1]
    )
    monkeypatch.setattr(
        os,
        "replace",
        lambda s, d: (events.append(os.path.basename(d)), real_replace(s, d))[1],
    )

    vc._write_manifest([], [])

    assert events.index("fsync") < events.index(vcmod._MANIFEST_NAME)


def test_manifest_rename_is_made_durable_by_fsyncing_the_directory(
    tmp_path, monkeypatch
):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    events = []
    real_open, real_fsync, real_replace = os.open, os.fsync, os.replace
    dir_fds = set()

    def tracking_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.path.isdir(path):
            dir_fds.add(fd)
        return fd

    def tracking_fsync(fd):
        events.append("dir-fsync" if fd in dir_fds else "file-fsync")
        return real_fsync(fd)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "fsync", tracking_fsync)
    monkeypatch.setattr(
        os, "replace", lambda s, d: (events.append("replace"), real_replace(s, d))[1]
    )

    vc._write_manifest([], [])

    assert "dir-fsync" in events
    assert events.index("replace") < events.index("dir-fsync")


def test_manifest_write_tolerates_directory_fsync_failure(tmp_path, monkeypatch):
    vc, _cache, _vol = _mk_cache_with_volume(tmp_path)
    real_open = os.open

    def deny_dir_open(path, flags, *args, **kwargs):
        if os.path.isdir(path):
            raise OSError("directory open not supported")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_dir_open)

    vc._write_manifest([], [])

    assert vc._read_manifest() is not None
