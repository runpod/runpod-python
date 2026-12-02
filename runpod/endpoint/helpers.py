"""Helper functions for the Runpod Endpoint API."""

from typing import Optional

from runpod.error import JobError, QueryError

# Terminal job statuses; a job in any of these never changes again.
FINAL_STATES = ["COMPLETED", "FAILED", "TIMED_OUT", "CANCELLED"]

# Exception Messages
UNAUTHORIZED_MSG = "401 Unauthorized | Make sure Runpod API key is set and valid."
API_KEY_NOT_SET_MSG = (
    "Expected `runpod.api_key` to be initialized. "
    "You can solve this by setting `runpod.api_key = 'your-key'`. "
    "An API key can be generated at "
    "https://console.runpod.io/user/settings"
)


def raise_for_redirect(status: int) -> None:
    if status in range(300, 400):
        raise QueryError("unexpected redirect", status_code=status)


def is_completed(status: str) -> bool:
    """Returns true if status is one of the possible final states for a serverless request."""
    return status in FINAL_STATES


def raise_for_job_state(job_id: str, status: str, error: Optional[str] = None) -> None:
    """Raise JobError when a job ended in a final state other than COMPLETED."""
    if status != "COMPLETED" and is_completed(status):
        raise JobError(job_id, status, error)
