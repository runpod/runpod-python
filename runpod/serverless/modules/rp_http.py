"""
    This module is used to handle HTTP requests.
"""

import asyncio
import json
import os

from aiohttp import ClientConnectionError, ClientError
from aiohttp_retry import FibonacciRetry, RetryClient

from runpod._serialization import validate_json
from runpod.http_client import ClientSession
from runpod.serverless.modules.rp_logger import RunPodLogger

from .worker_state import WORKER_ID

JOB_DONE_URL_TEMPLATE = str(
    os.environ.get("RUNPOD_WEBHOOK_POST_OUTPUT", "JOB_DONE_URL")
)
JOB_DONE_URL = JOB_DONE_URL_TEMPLATE.replace("$RUNPOD_POD_ID", WORKER_ID)

JOB_STREAM_URL_TEMPLATE = str(
    os.environ.get("RUNPOD_WEBHOOK_POST_STREAM", "JOB_STREAM_URL")
)
JOB_STREAM_URL = JOB_STREAM_URL_TEMPLATE.replace("$RUNPOD_POD_ID", WORKER_ID)

log = RunPodLogger()

TRANSMIT_ATTEMPTS = 3

# aiohttp-retry only retries on exceptions it is told about. Without this set a
# single connection reset or timeout drops the job result.
TRANSIENT_NETWORK_ERRORS = (ClientConnectionError, asyncio.TimeoutError)


async def _transmit(client_session: ClientSession, url, job_data, request_id):
    """
    Wrapper for transmitting results via POST.

    The request id is sent per request: the session is shared with job polling
    and other jobs, so it must not carry any one job's id in its headers.
    """
    retry_options = FibonacciRetry(
        attempts=TRANSMIT_ATTEMPTS, exceptions=TRANSIENT_NETWORK_ERRORS
    )
    retry_client = RetryClient(
        client_session=client_session, retry_options=retry_options
    )

    kwargs = {
        "data": job_data,
        "headers": {
            "charset": "utf-8",
            "X-Request-ID": request_id,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        "raise_for_status": True,
    }

    async with retry_client.post(url, **kwargs) as client_response:
        await client_response.text()


async def _handle_result(
    session: ClientSession, job_data, job, url_template, log_message, is_stream=False
):
    """
    A helper function to handle the result, either for sending or streaming.
    """
    try:
        try:
            validate_json(job_data, "job result")
            serialized_job_data = json.dumps(
                job_data, ensure_ascii=False, allow_nan=False
            )
        except (TypeError, ValueError, RecursionError) as err:
            if job_data.get("status") == "IN_PROGRESS":
                # a progress update must never end the job
                log.error(f"Error while sending progress update. | {err}", job["id"])
                return

            error = {
                "error_type": "SerializationError",
                "error_message": str(err),
            }
            serialized_job_data = json.dumps({"error": json.dumps(error)})
            url_template = JOB_DONE_URL
            log.error(f"Error while returning job result. | {err}", job["id"])

        is_stream = "true" if is_stream else "false"
        url = url_template.replace("$ID", job["id"]) + f"&isStream={is_stream}"

        await _transmit(session, url, serialized_job_data, job["id"])
        log.debug(f"{log_message}", job["id"])

    except (ClientError, asyncio.TimeoutError) as err:
        log.error(f"Failed to return job results. | {err}", job["id"])

    except (TypeError, ValueError, RuntimeError) as err:
        log.error(f"Error while returning job result. | {err}", job["id"])

    finally:
        # job_data status is used for local development with FastAPI
        if (
            url_template == JOB_DONE_URL
            and job_data.get("status", None) != "IN_PROGRESS"
        ):
            log.info("Finished.", job["id"])


async def send_result(session, job_data, job, is_stream=False):
    """
    Return the job results.
    """
    await _handle_result(
        session, job_data, job, JOB_DONE_URL, "Results sent.", is_stream=is_stream
    )


async def stream_result(session, job_data, job):
    """
    Return the stream job results.
    """
    await _handle_result(
        session, job_data, job, JOB_STREAM_URL, "Intermediate results sent."
    )
