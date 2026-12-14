"""Every serverless test starts with an empty JobsProgress and no mirror.

JobsProgress is a process-wide singleton. A job left in it by one test counts
as in progress for the next test that runs a JobScaler in the same process,
which then never takes a job. Under pytest-xdist, which tests share a process
depends on scheduling, so a leak shows up as an intermittent failure far from
the test that caused it.

The two tests run in order in one process: the first leaves state behind on
purpose, the second checks that it does not see it.
"""

from runpod.serverless.modules.worker_state import JobsProgress


class _RecordingMirror:
    def __init__(self):
        self.snapshots: list[str] = []

    def set(self, snapshot: str) -> None:
        self.snapshots.append(snapshot)


def test_a_test_may_leave_a_job_and_a_mirror_behind():
    jobs = JobsProgress()
    jobs.set_mirror(_RecordingMirror())
    jobs.add("left-behind")
    assert jobs.get_job_count() == 1


def test_the_next_test_starts_with_no_jobs_and_no_mirror():
    jobs = JobsProgress()
    assert jobs.get_job_list() is None
    assert jobs._mirror is None
