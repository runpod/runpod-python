import pytest

from runpod.serverless.modules.worker_state import JobsProgress


def _reset_jobs_progress() -> None:
    jobs = JobsProgress()
    # Detach first so clearing does not push a snapshot to a stale mirror.
    jobs._mirror = None
    jobs.clear()


@pytest.fixture(autouse=True)
def empty_jobs_progress():
    """Start and end every serverless test with an empty JobsProgress.

    JobsProgress is a process-wide singleton. A job left in it counts as in
    progress for the next JobScaler in the same process, which then never
    takes a job. Under pytest-xdist the next test in that process is decided
    by scheduling, so a leak fails some unrelated test only some of the time.
    """
    _reset_jobs_progress()
    yield
    _reset_jobs_progress()
