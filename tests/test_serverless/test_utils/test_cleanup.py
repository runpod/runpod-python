"""
Test cleanup.py
"""

import os
from unittest.mock import patch

import pytest

from runpod.serverless.utils import rp_cleanup, rp_download


def test_clean_no_folders():
    """
    Test clean() with no folders.
    """
    with patch("shutil.rmtree") as mock_rmtree, patch(
        "os.remove"
    ) as mock_remove, patch("os.path.exists", return_value=False):
        rp_cleanup.clean()
        assert mock_rmtree.call_count == 3
        mock_rmtree.assert_any_call("input_objects", ignore_errors=True)
        mock_rmtree.assert_any_call("output_objects", ignore_errors=True)
        mock_rmtree.assert_any_call("job_files", ignore_errors=True)
        mock_remove.assert_not_called()


def test_clean_with_output_zip():
    """
    Test clean() with output.zip.
    """
    with patch("shutil.rmtree") as mock_rmtree, patch(
        "os.remove"
    ) as mock_remove, patch("os.path.exists", return_value=True):
        rp_cleanup.clean()
        assert mock_rmtree.call_count == 3
        mock_remove.assert_called_once_with("output.zip")


def test_clean_with_folders():
    """
    Test clean() with folders.
    """
    with patch("shutil.rmtree") as mock_rmtree, patch(
        "os.remove"
    ) as mock_remove, patch("os.path.exists", return_value=False):
        rp_cleanup.clean(["test_folder1", "test_folder2"])
        assert mock_rmtree.call_count == 5
        mock_rmtree.assert_any_call("test_folder1", ignore_errors=True)
        mock_rmtree.assert_any_call("test_folder2", ignore_errors=True)
        mock_remove.assert_not_called()


class _FakeResponse:
    """Minimal streamed response for rp_download.download_files_from_urls."""

    headers = {"Content-Length": "4"}

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=1024):
        yield b"data"

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    """Run in an empty cwd, as a worker does, so relative paths stay isolated."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


# backoff (third-party, latest release) calls asyncio.iscoroutinefunction when it
# decorates the per-call download function. Python 3.14 deprecates that API, so
# scope the ignore to the tests that download instead of widening the global filters.
_ignore_backoff_deprecation = pytest.mark.filterwarnings(
    "ignore:'asyncio.iscoroutinefunction' is deprecated:DeprecationWarning"
)


def _download(job_id):
    with patch(
        "runpod.serverless.utils.rp_download.safe_get", return_value=_FakeResponse()
    ):
        paths = rp_download.download_files_from_urls(job_id, "https://example.com/a.png")
    assert os.path.isfile(paths[0])


@_ignore_backoff_deprecation
def test_clean_removes_downloaded_files(workdir):
    _download("job-1")

    rp_cleanup.clean()

    assert os.listdir(workdir) == []


@_ignore_backoff_deprecation
def test_clean_removes_downloads_of_every_job(workdir):
    _download("job-1")
    _download("job-2")

    rp_cleanup.clean()

    assert os.listdir(workdir) == []


@_ignore_backoff_deprecation
def test_clean_with_job_id_only_removes_that_job(workdir):
    _download("job-1")
    _download("job-2")

    rp_cleanup.clean(job_id="job-1")

    assert os.listdir(workdir / "jobs") == ["job-2"]


@_ignore_backoff_deprecation
def test_clean_keeps_other_content_in_jobs_dir(workdir):
    _download("job-1")
    (workdir / "jobs" / "job-1" / "notes.txt").write_text("mine")
    (workdir / "jobs" / "unrelated").mkdir()

    rp_cleanup.clean()

    assert (workdir / "jobs" / "job-1" / "notes.txt").read_text() == "mine"
    assert (workdir / "jobs" / "unrelated").is_dir()
    assert not (workdir / "jobs" / "job-1" / "downloaded_files").exists()


@pytest.mark.parametrize("bad_job_id", ["../victim", "a/b", "..", "."])
def test_clean_rejects_job_id_with_path_components(workdir, bad_job_id):
    (workdir / "victim").mkdir()
    (workdir / "victim" / "downloaded_files").mkdir()

    with pytest.raises(ValueError):
        rp_cleanup.clean(job_id=bad_job_id)

    assert (workdir / "victim" / "downloaded_files").is_dir()


def _symlinked_job(workdir):
    """Make jobs/linked point at an unrelated directory holding downloaded_files."""
    victim = workdir / "victim"
    (victim / "downloaded_files").mkdir(parents=True)
    (workdir / "jobs").mkdir(exist_ok=True)
    (workdir / "jobs" / "linked").symlink_to(victim, target_is_directory=True)
    return victim


@_ignore_backoff_deprecation
def test_clean_skips_symlinked_job_dir(workdir):
    _download("job-1")
    victim = _symlinked_job(workdir)

    rp_cleanup.clean()

    assert (victim / "downloaded_files").is_dir()
    assert (workdir / "jobs" / "linked").is_symlink()
    assert not (workdir / "jobs" / "job-1").exists()


def test_clean_with_job_id_skips_symlinked_job_dir(workdir):
    victim = _symlinked_job(workdir)

    rp_cleanup.clean(job_id="linked")

    assert (victim / "downloaded_files").is_dir()
    assert (workdir / "jobs" / "linked").is_symlink()


def test_clean_with_job_id_keeps_shared_paths(workdir):
    for shared in ("input_objects", "output_objects", "job_files"):
        (workdir / shared).mkdir()
    (workdir / "output.zip").write_bytes(b"zip")

    rp_cleanup.clean(job_id="job-1")

    for shared in ("input_objects", "output_objects", "job_files"):
        assert (workdir / shared).is_dir()
    assert (workdir / "output.zip").is_file()


def test_clean_with_job_id_still_removes_folder_list(workdir):
    (workdir / "extra").mkdir()

    rp_cleanup.clean(["extra"], job_id="job-1")

    assert not (workdir / "extra").exists()


def test_clean_logs_failed_download_removal(workdir):
    downloads = workdir / "jobs" / "job-1" / "downloaded_files"
    downloads.mkdir(parents=True)
    real_rmtree = rp_cleanup.shutil.rmtree

    def rmtree_denied(path, ignore_errors=False, **kwargs):
        if not ignore_errors:
            raise PermissionError(13, "Permission denied", str(path))
        return real_rmtree(path, ignore_errors=ignore_errors, **kwargs)

    with patch("shutil.rmtree", side_effect=rmtree_denied), patch(
        "runpod._logger.RunPodLogger.warn"
    ) as mock_warn:
        rp_cleanup.clean(job_id="job-1")

    mock_warn.assert_called_once()
    message = mock_warn.call_args.args[0]
    assert os.path.join("jobs", "job-1", "downloaded_files") in message
    assert "Permission denied" in message
