"""Every serverless test starts with an empty JobsProgress and no mirror.

JobsProgress is a process-wide singleton. A job left in it by one test counts
as in progress for the next test that runs a JobScaler in the same process,
which then never takes a job. Under pytest-xdist, which tests share a process
depends on scheduling, so a leak shows up as an intermittent failure far from
the test that caused it.

The check needs two tests in one process: the first leaves state behind on
purpose, the second checks that it does not see it. Run in this suite under
xdist, the two could land in different processes and pass without the reset.
So the pair runs in a serial pytest subprocess that loads this directory's
conftest, and the outer test checks both passed.
"""

import os
import subprocess
import sys
import textwrap

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SERVERLESS_CONFTEST = "tests.test_serverless.conftest"
SUBPROCESS_TIMEOUT_SECONDS = 120

LEAVE_THEN_CHECK = textwrap.dedent(
    """
    from runpod.serverless.modules.worker_state import JobsProgress


    class RecordingMirror:
        def __init__(self):
            self.snapshots = []

        def set(self, snapshot):
            self.snapshots.append(snapshot)


    def test_a_test_may_leave_a_job_and_a_mirror_behind():
        jobs = JobsProgress()
        jobs.set_mirror(RecordingMirror())
        jobs.add("left-behind")
        assert jobs.get_job_count() == 1


    def test_the_next_test_starts_with_no_jobs_and_no_mirror():
        jobs = JobsProgress()
        assert jobs.get_job_list() is None
        assert jobs._mirror is None
    """
)


def test_state_left_in_jobs_progress_does_not_reach_the_next_test(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "test_leave_then_check.py").write_text(LEAVE_THEN_CHECK)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            SERVERLESS_CONFTEST,
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            "-q",
            str(tmp_path),
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": REPO_ROOT},
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout, result.stdout
