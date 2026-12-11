"""
Runpod Tips
"""

import json

import runpod.serverless.modules.rp_logger as RunPodLogger

log = RunPodLogger.RunPodLogger()

BYTES_PER_MB = 1_000_000
RETURN_SIZE_LIMIT_MB = 20


def check_return_size(return_body):
    """
    Checks the size of the return body.
    If the size is above 20MB, it will recommend using storage upload.

    The size is that of the serialized body, which is what is sent over the
    wire. This is advisory only: it must never fail the job that produced the
    body, so every error is logged at debug level and swallowed.
    """
    try:
        size_bytes = len(
            json.dumps(return_body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        )
        if size_bytes > RETURN_SIZE_LIMIT_MB * BYTES_PER_MB:
            size_mb = round(size_bytes / BYTES_PER_MB, 2)
            log.tip(
                f"Your return body is {size_mb} MB which exceeds the "
                f"{RETURN_SIZE_LIMIT_MB} MB limit. "
                "Consider using S3 upload and returning the object's URL instead."
            )
    except Exception as err:  # noqa: BLE001 - advisory check must never fail a job
        log.debug(f"Skipped return size check. | {err}")
