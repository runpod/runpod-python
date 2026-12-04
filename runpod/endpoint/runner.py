"""
Runpod | Python | Endpoint Runner
"""

import time
from typing import Any, Dict, Optional

import requests
from requests.adapters import HTTPAdapter, Retry

from runpod.api.http import SyncHTTPClient
from runpod.api.routes import Route, endpoint_base_url
from runpod.endpoint.helpers import (
    API_KEY_NOT_SET_MSG,
    FINAL_STATES,
    UNAUTHORIZED_MSG,
    is_completed,
    raise_for_job_state,
    raise_for_redirect,
)


POLL_INTERVAL_SECONDS = 1
# Per-request cap on a status poll; the caller's remaining budget can be lower.
STATUS_REQUEST_TIMEOUT_SECONDS = 10


# ---------------------------------------------------------------------------- #
#                                    Client                                    #
# ---------------------------------------------------------------------------- #
class RunPodClient:
    """A client for running endpoint calls."""

    def __init__(self, api_key: Optional[str] = None):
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

        # Use provided api_key or fall back to global
        self.api_key = api_key or global_api_key

        if self.api_key is None:
            raise RuntimeError(API_KEY_NOT_SET_MSG)

        self.rp_session = requests.Session()
        retries = Retry(total=5, backoff_factor=1, status_forcelist=[408, 429])
        adapter = HTTPAdapter(max_retries=retries)
        # Endpoint URLs are https in production; mount both schemes.
        self.rp_session.mount("http://", adapter)
        self.rp_session.mount("https://", adapter)

        self.headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

        self.endpoint_url_base = endpoint_base_url()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        """Close the client's connection pool."""
        self.rp_session.close()

    def _request(
        self,
        method: str,
        endpoint: str,
        data: Optional[dict] = None,
        timeout: float = 10,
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
        client = SyncHTTPClient(self.endpoint_url_base, session=self.rp_session)
        with client.stream(
            Route(method, endpoint), headers=self.headers, json=data, timeout=timeout
        ) as response:
            raise_for_redirect(response.status_code)
            if response.status_code == 401:
                raise RuntimeError(UNAUTHORIZED_MSG)

            response.raise_for_status()
            return response.json()

    def post(self, endpoint: str, data: Optional[dict], timeout: float = 10):
        """Post to the endpoint."""
        return self._request("POST", endpoint, data, timeout)

    def get(self, endpoint: str, timeout: float = 10):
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

        self.job_status: Optional[str] = None
        self.job_output: object = None
        self.job_error: Optional[str] = None

    def _fetch_job(
        self, source: str = "status", timeout: float = STATUS_REQUEST_TIMEOUT_SECONDS
    ) -> Dict[str, Any]:
        """Returns the raw json of the status, raises an exception if invalid"""
        status_url = Route(
            "GET",
            "{endpoint_id}/{source}/{job_id}",
            endpoint_id=self.endpoint_id,
            source=source,
            job_id=self.job_id,
        ).resolved_path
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

    def output(self, timeout: float = 0) -> Any:
        """
        Returns the output of the job request.

        Args:
            timeout: The number of seconds to wait for the server to send data before giving up.

        Raises:
            TimeoutError: The job did not finish within timeout.
            JobError: The job ended FAILED, TIMED_OUT or CANCELLED.
        """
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
            job_state = self._fetch_job()
            if not is_completed(job_state["status"]):
                return job_state.get("output", None)
        elif self.job_status == "COMPLETED" and self.job_output is None:
            # stream() caches a terminal status without the aggregate
            # output; fetch it from /status before returning the result
            self._fetch_job()

        assert self.job_status is not None
        raise_for_job_state(self.job_id, self.job_status, self.job_error)
        return self.job_output

    def _poll_status(self, deadline: float) -> str:
        """Returns the job status, bounding the request by the time left."""
        if self.job_status is not None:
            return self.job_status

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Job timed out.")

        request_timeout = min(STATUS_REQUEST_TIMEOUT_SECONDS, remaining)
        return self._fetch_job(timeout=request_timeout)["status"]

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
            Route(
                "POST",
                "{endpoint_id}/cancel/{job_id}",
                endpoint_id=self.endpoint_id,
                job_id=self.job_id,
            ).resolved_path,
            data=None, 
            timeout=timeout
        )


# ---------------------------------------------------------------------------- #
#                                   Endpoint                                   #
# ---------------------------------------------------------------------------- #
class Endpoint:
    """Manages an endpoint to run jobs on the Runpod service."""

    def __init__(self, endpoint_id: str, api_key: Optional[str] = None):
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

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        """Close the endpoint's connection pool after its jobs finish."""
        self.rp_client.close()

    def run(self, request_input: Dict[str, Any]) -> Job:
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
            Route("POST", "{endpoint_id}/run", endpoint_id=self.endpoint_id).resolved_path,
            request_input
        )
        return Job(self.endpoint_id, job_request["id"], self.rp_client)

    def run_sync(
        self, request_input: Dict[str, Any], timeout: int = 86400
    ) -> Dict[str, Any]:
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
            Route(
                "POST", "{endpoint_id}/runsync", endpoint_id=self.endpoint_id
            ).resolved_path,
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

    def health(self, timeout: int = 3) -> Dict[str, Any]:
        """
        Check the health of the endpoint (number/state of workers, number/state of requests).

        Args:
            timeout: The number of seconds to wait for the server to respond before giving up.
        """
        return self.rp_client.get(
            Route("GET", "{endpoint_id}/health", endpoint_id=self.endpoint_id).resolved_path,
            timeout=timeout
        )

    def purge_queue(self, timeout: int = 3) -> Dict[str, Any]:
        """
        Purges the endpoint's job queue and returns the result of the purge request.

        Args:
            timeout: The number of seconds to wait for the server to respond before giving up.
        """
        return self.rp_client.post(
            Route(
                "POST", "{endpoint_id}/purge-queue", endpoint_id=self.endpoint_id
            ).resolved_path,
            data=None, 
            timeout=timeout
        )
