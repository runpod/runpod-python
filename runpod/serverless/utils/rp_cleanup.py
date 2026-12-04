"""
runpod | serverless | cleanup.py

Called to clean up the worker pod after a job is completed.
"""

import os
import shutil
from typing import List, Optional

from runpod.serverless.modules.rp_logger import RunPodLogger

log = RunPodLogger()

# Must match the layout written by rp_download.download_files_from_urls:
# jobs/<job_id>/downloaded_files
JOBS_DIR = "jobs"
DOWNLOADED_FILES_DIR = "downloaded_files"


def _remove_job_downloads(job_id: str) -> None:
    """Remove jobs/<job_id>/downloaded_files, then prune now-empty parents.

    Only the directory rp_download creates is removed; anything else a user
    placed under jobs/ is left alone, and parents are removed only if empty.
    A symlinked job directory is skipped so cleanup never deletes through it.
    """
    job_dir = os.path.join(JOBS_DIR, job_id)
    if os.path.islink(job_dir):
        return
    downloads = os.path.join(job_dir, DOWNLOADED_FILES_DIR)
    if not os.path.isdir(downloads):
        return  # nothing of ours here; do not prune a directory we did not create
    try:
        shutil.rmtree(downloads)
    except OSError as err:
        # Surface the failure so leaked disk is visible, then remove what we can.
        log.warn(f"Failed to remove {downloads}: {err}")
        shutil.rmtree(downloads, ignore_errors=True)
        return
    for directory in (job_dir, JOBS_DIR):
        try:
            os.rmdir(directory)
        except OSError:
            return  # not empty, or already gone


def _remove_downloads(job_id: Optional[str]) -> None:
    if job_id is not None:
        if job_id in ("", ".", "..") or os.path.basename(job_id) != job_id:
            raise ValueError(f"Invalid job_id for cleanup: {job_id!r}")
        _remove_job_downloads(job_id)
        return

    try:
        job_ids = os.listdir(JOBS_DIR)
    except OSError:
        return
    for name in job_ids:
        _remove_job_downloads(name)


def _remove_shared_paths() -> None:
    """Remove paths shared by every job on the worker, such as rp_download.file()'s job_files."""
    shutil.rmtree("input_objects", ignore_errors=True)
    shutil.rmtree("output_objects", ignore_errors=True)
    shutil.rmtree("job_files", ignore_errors=True)
    if os.path.exists("output.zip"):
        os.remove("output.zip")


def clean(folder_list: Optional[List[str]] = None, job_id: Optional[str] = None):
    """
    Removes the download folders created for a job.

    Removes input_objects, output_objects, job_files, output.zip and the
    jobs/<job_id>/downloaded_files directories written by rp_download. With
    ``job_id`` only that job's downloads (and ``folder_list``) are removed; the
    shared paths are left for other jobs. Without it, everything is removed.
    """
    _remove_downloads(job_id)

    if job_id is None:
        _remove_shared_paths()

    if folder_list is not None:
        for folder in folder_list:
            shutil.rmtree(folder, ignore_errors=True)
