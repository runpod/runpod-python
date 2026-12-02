"""Module for running endpoints asynchronously."""

# pylint: disable=too-few-public-methods,R0801

import asyncio
from typing import Any, Dict, Optional

from runpod.api.http import HTTPClient
from runpod.api.routes import Route, endpoint_base_url
from runpod.endpoint.helpers import (
    FINAL_STATES,
    is_completed,
    raise_for_job_state,
    raise_for_redirect,
)
from runpod.http_client import ClientSession


class Job:
    """Class representing a job for an asynchronous endpoint"""

    def __init__(self, endpoint_id: str, job_id: str, session: ClientSession, headers: dict):
        """
        Initialize a Job instance.
        
        Args:
            endpoint_id: The identifier for the endpoint.
            job_id: The identifier for the job.
            session: The aiohttp ClientSession.
            headers: Headers to use for requests.
        """
        self.endpoint_id = endpoint_id
        self.job_id = job_id
        self.session = session
        self.endpoint_url_base = endpoint_base_url()
        self.headers = headers

        self.job_status = None
        self.job_output = None
        self.job_error = None

    async def _fetch_job(self, source: str = "status") -> Dict[str, Any]:
        """Returns the raw json of the status, raises an exception if invalid.

        Args:
            source: The URL source path of the job status.
        """
        route = Route(
            "GET",
            "{endpoint_id}/{source}/{job_id}",
            endpoint_id=self.endpoint_id,
            source=source,
            job_id=self.job_id,
        )
        client = HTTPClient(self.endpoint_url_base, session=self.session)
        async with client.stream(
            route, headers=self.headers, timeout=self.session.timeout
        ) as response:
            raise_for_redirect(response.status)
            job_state = await response.json()

        if is_completed(job_state["status"]):
            self.job_status = job_state["status"]
            self.job_output = job_state.get("output", None)
            self.job_error = job_state.get("error", None)

        return job_state

    async def status(self) -> str:
        """Gets jobs' status

        Returns:
            COMPLETED, FAILED or IN_PROGRESS
        """
        if self.job_status is not None:
            return self.job_status

        job_state = await self._fetch_job()
        return job_state["status"]

    async def _wait_for_completion(self):
        while not is_completed(await self.status()):
            await asyncio.sleep(1)

    async def output(self, timeout: int = 0) -> Any:
        """Waits for serverless API job to complete or fail

        Args:
            timeout: Seconds to wait for completion. 0 (default) does not
                wait, matching the sync client: an unfinished job returns
                its current output.

        Returns:
            Output of job
        Raises:
            TimeoutError: The job did not finish within timeout.
            JobError: The job ended FAILED, TIMED_OUT or CANCELLED.
        """
        if self.job_status is not None:
            if self.job_status == "COMPLETED" and self.job_output is None:
                # stream() caches a terminal status without the aggregate
                # output; fetch it from /status before returning the result
                await self._fetch_job()
            raise_for_job_state(self.job_id, self.job_status, self.job_error)
            return self.job_output

        if timeout > 0:
            try:
                await asyncio.wait_for(self._wait_for_completion(), timeout)
            except asyncio.TimeoutError as exc:
                raise TimeoutError("Job timed out.") from exc

        job_data = await self._fetch_job()
        raise_for_job_state(self.job_id, job_data["status"], job_data.get("error"))
        return job_data.get("output", None)

    async def stream(self) -> Any:
        """Returns a generator that yields the output of the job request."""
        while True:
            await asyncio.sleep(1)
            stream_partial = await self._fetch_job(source="stream")
            if (
                stream_partial["status"] not in FINAL_STATES
                or len(stream_partial.get("stream", [])) > 0
            ):
                for chunk in stream_partial.get("stream", []):
                    yield chunk["output"]
            elif stream_partial["status"] in FINAL_STATES:
                break

    async def cancel(self) -> dict:
        """Cancels current job

        Returns:
            Output of cancel operation
        """
        route = Route(
            "POST",
            "{endpoint_id}/cancel/{job_id}",
            endpoint_id=self.endpoint_id,
            job_id=self.job_id,
        )
        client = HTTPClient(self.endpoint_url_base, session=self.session)
        async with client.stream(
            route, headers=self.headers, timeout=self.session.timeout
        ) as resp:
            raise_for_redirect(resp.status)
            return await resp.json()


class Endpoint:
    """Class for running endpoint"""

    def __init__(self, endpoint_id: str, session: ClientSession, 
                 api_key: Optional[str] = None):
        """
        Initialize an async Endpoint instance.
        
        Args:
            endpoint_id: The identifier for the endpoint.
            session: The aiohttp ClientSession.
            api_key: Optional API key for this endpoint instance.
        """
        from runpod import (  # pylint: disable=import-outside-toplevel
            api_key as global_api_key,
        )
        
        self.endpoint_id = endpoint_id
        self.session = session
        self.endpoint_url_base = endpoint_base_url()
        self.endpoint_url = Route(
            "POST", "{endpoint_id}/run", endpoint_id=self.endpoint_id
        ).url(self.endpoint_url_base)
        
        # Store instance API key for future requests
        self.api_key = api_key or global_api_key
        
        if self.api_key is None:
            raise RuntimeError("API key must be provided or set globally")
        
        self.headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

    async def run(self, endpoint_input: dict) -> Job:
        """
        Runs endpoint with specified input.

        Args:
            endpoint_input: any dictionary with input

        Returns:
            Newly created job
        """
        if "input" not in endpoint_input:
            endpoint_input = {"input": endpoint_input}

        client = HTTPClient(self.endpoint_url_base, session=self.session)
        async with client.stream(
            Route("POST", "{endpoint_id}/run", endpoint_id=self.endpoint_id),
            headers=self.headers,
            json=endpoint_input,
            timeout=self.session.timeout,
        ) as resp:
            raise_for_redirect(resp.status)
            json_resp = await resp.json()

        # Create job with endpoint's headers
        job_headers = self.headers.copy()
        job_headers["X-Request-ID"] = json_resp["id"]
        return Job(self.endpoint_id, json_resp["id"], self.session, job_headers)

    async def health(self) -> dict:
        """
        Checks health of endpoint

        Returns:
            Health of endpoint
        """
        client = HTTPClient(self.endpoint_url_base, session=self.session)
        async with client.stream(
            Route("GET", "{endpoint_id}/health", endpoint_id=self.endpoint_id),
            headers=self.headers,
            timeout=self.session.timeout,
        ) as resp:
            raise_for_redirect(resp.status)
            return await resp.json()

    async def purge_queue(self) -> dict:
        """
        Purges queue of endpoint

        Returns:
            Purge status
        """
        client = HTTPClient(self.endpoint_url_base, session=self.session)
        async with client.stream(
            Route("POST", "{endpoint_id}/purge-queue", endpoint_id=self.endpoint_id),
            headers=self.headers,
            timeout=self.session.timeout,
        ) as resp:
            raise_for_redirect(resp.status)
            return await resp.json()
