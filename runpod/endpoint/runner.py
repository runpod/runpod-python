"""
Runpod | Python | Endpoint Runner
"""

import time
from contextvars import ContextVar
from typing import Any

import requests
from requests.adapters import HTTPAdapter, Retry
from urllib3.util import Timeout

from runpod.endpoint.helpers import (
    API_KEY_NOT_SET_MSG,
    FINAL_STATES,
    UNAUTHORIZED_MSG,
    is_completed,
    raise_for_job_state,
)

POLL_INTERVAL_SECONDS = 1
# Per-request cap on a status poll; the caller's remaining budget can be lower.
STATUS_REQUEST_TIMEOUT_SECONDS = 10

# Only one status request is bounded by a job's deadline. The request-local
# context avoids changing the shared session/adapter or unrelated jobs.
_status_poll: ContextVar[tuple["RunPodClient", str, float] | None] = ContextVar(
    "status_poll", default=None
)
# Retry context must not extend into requests' response hooks, which execute
# after HTTPAdapter.send() returns and may make independent session requests.
_status_retry_deadline: ContextVar[float | None] = ContextVar(
    "status_retry_deadline", default=None
)


class _StatusPollExpired(Exception):
    """Internal signal that passes through requests without being wrapped."""


class _StatusTimeout(Timeout):
    """Recompute the timeout whenever urllib3 starts another attempt."""

    def __init__(self, timeout: float, deadline: float):
        super().__init__(connect=timeout, read=timeout, total=_time_left(deadline))
        self._cap = timeout
        self._deadline = deadline

    def clone(self):
        # urllib3 clones the original timeout for each retry; a fixed timeout
        # would allow the retry to spend the same budget again.
        return Timeout(connect=self._cap, read=self._cap, total=_time_left(self._deadline))


def _time_left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _StatusPollExpired
    return remaining


class _StatusRetry(Retry):
    def sleep(self, response=None):
        deadline = _status_retry_deadline.get()
        if deadline is None:
            return super().sleep(response)

        # urllib3 calls sleep after discarding/draining the failed response.
        # Preserve its Retry-After precedence and exponential backoff, but
        # never sleep beyond the job's deadline to schedule another request.
        delay = None
        if self.respect_retry_after_header and response:
            delay = self.get_retry_after(response)
        if not delay:
            delay = self.get_backoff_time()
        remaining = _time_left(deadline)
        if delay >= remaining:
            time.sleep(remaining)
            raise _StatusPollExpired
        if delay > 0:
            time.sleep(delay)


class _StatusAdapter(HTTPAdapter):
    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        # A status timeout marks the specific HTTP attempt. Scope the retry
        # deadline to the adapter call, never to Session.request() as a whole.
        deadline = timeout._deadline if isinstance(timeout, _StatusTimeout) else None
        token = (
            _status_retry_deadline.set(deadline)
            if _status_retry_deadline.get() != deadline else None
        )
        try:
            return super().send(
                request, stream=stream, timeout=timeout, verify=verify, cert=cert, proxies=proxies
            )
        finally:
            if token is not None:
                _status_retry_deadline.reset(token)


# ---------------------------------------------------------------------------- #
#                                    Client                                    #
# ---------------------------------------------------------------------------- #
class RunPodClient:
    """A client for running endpoint calls."""

    def __init__(self, api_key: str | None = None):
        """
        Initialize a RunPodClient instance.

        Args:
            api_key: Optional API key. If not provided, uses global api_key.

        Raises:
            RuntimeError: If the API key has not been initialized.
        """
        from runpod import (  # pylint: disable=import-outside-toplevel, cyclic-import
            api_key as global_api_key,
        )
        from runpod import (
            endpoint_url_base,
        )
        
        # Use provided api_key or fall back to global
        self.api_key = api_key or global_api_key
        
        if self.api_key is None:
            raise RuntimeError(API_KEY_NOT_SET_MSG)

        self.rp_session = requests.Session()
        retries = _StatusRetry(total=5, backoff_factor=1, status_forcelist=[408, 429])
        adapter = _StatusAdapter(max_retries=retries)
        # Endpoint URLs are https in production; mount both schemes.
        self.rp_session.mount("http://", adapter)
        self.rp_session.mount("https://", adapter)

        self.headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

        self.endpoint_url_base = endpoint_url_base

    def _request(
        self, method: str, endpoint: str, data: dict | None = None, 
        timeout: int = 10
    ):
        """
        Make a request to the specified endpoint using the given HTTP method.

        Args:
            method: The HTTP method to use ('GET' or 'POST').
            endpoint: The endpoint path to which the request will be made.
            data: The JSON payload to send with the request.
            timeout: The number of seconds to wait for the server to send data before giving up.

        Returns:
            The JSON response from the server.

        Raises:
            RuntimeError: If the response returns a 401 Unauthorized status.
            requests.HTTPError: If the response contains an unsuccessful status code.
        """
        url = f"{self.endpoint_url_base}/{endpoint}"
        poll = _status_poll.get()
        token = None
        request_timeout: int | float | Timeout = timeout
        if poll is not None:
            if poll[0] is self and poll[1] == endpoint and method == "GET":
                request_timeout = _StatusTimeout(timeout, poll[2])
            # Consume the poll marker before entering requests, since a
            # response hook can make an independent request to this exact URL.
            token = _status_poll.set(None)
        try:
            response = self.rp_session.request(
                method, url, headers=self.headers, json=data, timeout=request_timeout
            )
        finally:
            if token is not None:
                _status_poll.reset(token)

        if response.status_code == 401:
            raise RuntimeError(UNAUTHORIZED_MSG)

        response.raise_for_status()
        return response.json()

    def post(self, endpoint: str, data: dict, timeout: int = 10):
        """Post to the endpoint."""
        return self._request("POST", endpoint, data, timeout)

    def get(self, endpoint: str, timeout: int = 10):
        """Get from the endpoint."""
        return self._request("GET", endpoint, timeout=timeout)


# ---------------------------------------------------------------------------- #
#                                      Job                                     #
# ---------------------------------------------------------------------------- #
class Job:
    """Represents a job to be run on the Runpod service."""

    def __init__(self, endpoint_id: str, job_id: str, client: RunPodClient):
        """
        Initialize a Job instance with the given endpoint ID and job ID.

        Args:
            endpoint_id: The identifier for the endpoint.
            job_id: The identifier for the job.
            client: An instance of the RunPodClient to make requests with.
        """
        self.endpoint_id = endpoint_id
        self.job_id = job_id
        self.rp_client = client

        self.job_status = None
        self.job_output = None
        self.job_error = None

    def _fetch_job(
        self, source: str = "status", timeout: float = STATUS_REQUEST_TIMEOUT_SECONDS
    ) -> dict[str, Any]:
        """Returns the raw json of the status, raises an exception if invalid"""
        status_url = f"{self.endpoint_id}/{source}/{self.job_id}"
        job_state = self.rp_client.get(endpoint=status_url, timeout=timeout)

        if is_completed(job_state["status"]):
            self.job_status = job_state["status"]
            self.job_output = job_state.get("output", None)
            self.job_error = job_state.get("error", None)

        return job_state

    def status(self):
        """Returns the status of the job request."""
        if self.job_status is not None:
            return self.job_status

        return self._fetch_job()["status"]

    def output(self, timeout: int = 0) -> Any:
        """
        Returns the output of the job request.

        Args:
            timeout: The number of seconds to wait for the server to send data before giving up.

        Raises:
            TimeoutError: The job did not finish within timeout.
            JobError: The job ended FAILED, TIMED_OUT or CANCELLED.
        """
        deadline = None
        if timeout > 0:
            # Count elapsed wall-clock time, not sleeps: status requests
            # take time too and must not extend the caller's budget.
            deadline = time.monotonic() + timeout
            while True:
                status = self._poll_status(deadline)
                # Checked after the poll so a result that arrives late is
                # rejected rather than returned past the caller's budget.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Job timed out.")
                if is_completed(status):
                    break
                time.sleep(min(POLL_INTERVAL_SECONDS, remaining))

        if self.job_status is None:
            job_state = (
                self._fetch_job() if deadline is None else self._fetch_status_before_deadline(deadline)
            )
            if not is_completed(job_state["status"]):
                return job_state.get("output", None)
        elif self.job_status == "COMPLETED" and self.job_output is None:
            # stream() caches a terminal status without the aggregate
            # output; fetch it from /status before returning the result.
            # A timed output() call must keep its remaining budget here too.
            if deadline is None:
                self._fetch_job()
            else:
                self._fetch_status_before_deadline(deadline)

        raise_for_job_state(self.job_id, self.job_status, self.job_error)
        return self.job_output

    def _poll_status(self, deadline: float) -> str:
        """Returns the job status, bounding the request by the time left."""
        if self.job_status is not None:
            return self.job_status

        return self._fetch_status_before_deadline(deadline)["status"]

    def _fetch_status_before_deadline(self, deadline: float) -> dict[str, Any]:
        """Fetch a status response, including retries, within the job budget."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Job timed out.")

        request_timeout = min(STATUS_REQUEST_TIMEOUT_SECONDS, remaining)
        status_url = f"{self.endpoint_id}/status/{self.job_id}"
        token = _status_poll.set((self.rp_client, status_url, deadline))
        try:
            job_state = self._fetch_job(timeout=request_timeout)
        except _StatusPollExpired:
            raise TimeoutError("Job timed out.") from None
        except requests.RequestException as exc:
            # A final failed HTTP attempt may consume the remaining budget.
            # Preserve genuine transport errors that occur before expiry.
            if time.monotonic() >= deadline:
                raise TimeoutError("Job timed out.") from exc
            raise
        finally:
            _status_poll.reset(token)
        if time.monotonic() >= deadline:
            raise TimeoutError("Job timed out.")
        return job_state

    def stream(self) -> Any:
        """Returns a generator that yields the output of the job request."""
        while True:
            time.sleep(1)
            stream_partial = self._fetch_job(source="stream")
            if (
                stream_partial["status"] not in FINAL_STATES
                or len(stream_partial.get("stream", [])) > 0
            ):
                for chunk in stream_partial.get("stream", []):
                    yield chunk["output"]
            elif stream_partial["status"] in FINAL_STATES:
                break

    def cancel(self, timeout: int = 3) -> Any:
        """
        Cancels the job and returns the result of the cancellation request.

        Args:
            timeout: The number of seconds to wait for the server to respond before giving up.
        """
        return self.rp_client.post(
            f"{self.endpoint_id}/cancel/{self.job_id}", 
            data=None, 
            timeout=timeout
        )


# ---------------------------------------------------------------------------- #
#                                   Endpoint                                   #
# ---------------------------------------------------------------------------- #
class Endpoint:
    """Manages an endpoint to run jobs on the Runpod service."""

    def __init__(self, endpoint_id: str, api_key: str | None = None):
        """
        Initialize an Endpoint instance with the given endpoint ID.

        Args:
            endpoint_id: The identifier for the endpoint.
            api_key: Optional API key for this endpoint instance.

        Example:
            >>> endpoint = runpod.Endpoint("ENDPOINT_ID")
            >>> run_request = endpoint.run({"your_model_input_key": "your_model_input_value"})
            >>> print(run_request.status())
            >>> print(run_request.output())
        """
        self.endpoint_id = endpoint_id
        self.rp_client = RunPodClient(api_key=api_key)

    def run(self, request_input: dict[str, Any]) -> Job:
        """
        Run the endpoint with the given input.

        Args:
            request_input: The input to pass into the endpoint.

        Returns:
            A Job instance for the run request.
        """
        if "input" not in request_input:
            request_input = {"input": request_input}

        job_request = self.rp_client.post(
            f"{self.endpoint_id}/run", 
            request_input
        )
        return Job(self.endpoint_id, job_request["id"], self.rp_client)

    def run_sync(
        self, request_input: dict[str, Any], timeout: int = 86400
    ) -> dict[str, Any]:
        """
        Run the endpoint with the given input synchronously.

        Args:
            request_input: The input to pass into the endpoint.
            timeout: Maximum total seconds for the request and the wait for
                the job to complete.

        Raises:
            TimeoutError: The job did not finish within timeout.
            JobError: The job ended FAILED, TIMED_OUT or CANCELLED.
        """
        deadline = time.monotonic() + timeout
        if "input" not in request_input:
            request_input = {"input": request_input}

        job_request = self.rp_client.post(
            f"{self.endpoint_id}/runsync", 
            request_input, 
            timeout=timeout
        )

        # `timeout` is one budget shared by the HTTP call and the polling,
        # and it applies to completed responses as well.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Job timed out.")

        if is_completed(job_request["status"]):
            raise_for_job_state(
                job_request.get("id"), job_request["status"], job_request.get("error")
            )
            return job_request.get("output", None)

        return Job(
            self.endpoint_id, job_request["id"], self.rp_client
        ).output(timeout=remaining)

    def health(self, timeout: int = 3) -> dict[str, Any]:
        """
        Check the health of the endpoint (number/state of workers, number/state of requests).

        Args:
            timeout: The number of seconds to wait for the server to respond before giving up.
        """
        return self.rp_client.get(
            f"{self.endpoint_id}/health", 
            timeout=timeout
        )

    def purge_queue(self, timeout: int = 3) -> dict[str, Any]:
        """
        Purges the endpoint's job queue and returns the result of the purge request.

        Args:
            timeout: The number of seconds to wait for the server to respond before giving up.
        """
        return self.rp_client.post(
            f"{self.endpoint_id}/purge-queue", 
            data=None, 
            timeout=timeout
        )
