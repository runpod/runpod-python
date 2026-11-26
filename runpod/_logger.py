"""
PodWorker | modules | logging.py

Log Levels (Level - Value - Description)

NOTSET - 0 - No logging is configured, the logging system is effectively disabled.
DEBUG - 1 - Detailed information, typically of interest only when diagnosing problems. (Default)
INFO - 2 - Confirmation that things are working as expected.
WARN - 3 - An indication that something unexpected happened.
ERROR - 4 - Serious problem, the software has not been able to perform some function.
"""

from contextvars import ContextVar, Token
import json
import os
from typing import Optional

MAX_MESSAGE_LENGTH = 4096
TIP_LEVEL = "TIP"
LOG_LEVELS = ["NOTSET", "TRACE", "DEBUG", "INFO", "WARN", "ERROR"]
_batch_id: ContextVar[Optional[str]] = ContextVar("runpod_batch_id", default=None)


def _set_batch_id(batch_id: Optional[str]) -> Token:
    """Set the batch ID associated with the current job task."""
    return _batch_id.set(batch_id)


def _reset_batch_id(token: Token):
    """Restore the previous batch ID for the current job task."""
    _batch_id.reset(token)


def _validate_log_level(log_level):
    """
    Checks the debug level and returns the debug level name.
    """
    if isinstance(log_level, str):
        log_level = log_level.upper()

        if log_level not in LOG_LEVELS:
            raise ValueError(f"Invalid debug level: {log_level}")

        return log_level

    if isinstance(log_level, int):
        if log_level < 0 or log_level >= len(LOG_LEVELS):
            raise ValueError(f"Invalid debug level: {log_level}")

        return LOG_LEVELS[log_level]

    raise ValueError(f"Invalid debug level: {log_level}")


class RunPodLogger:
    """Singleton class for logging."""

    __instance = None
    level = _validate_log_level(
        os.environ.get(
            "RUNPOD_LOG_LEVEL", os.environ.get("RUNPOD_DEBUG_LEVEL", "DEBUG")
        )
    )

    def __new__(cls):
        if RunPodLogger.__instance is None:
            RunPodLogger.__instance = object.__new__(cls)
        return RunPodLogger.__instance

    def set_level(self, new_level):
        """
        Set the debug level for logging.
        Can be set to the name or value of the debug level.
        """
        self.level = _validate_log_level(new_level)
        self.info(f"Log level set to {self.level}")

    def log(self, message, message_level="INFO", job_id=None):
        """
        Log message to stdout if RUNPOD_DEBUG is true.
        """
        if self.level == "NOTSET":
            return

        # Tips are not a severity: they are always shown unless logging is off,
        # and "TIP" is intentionally absent from LOG_LEVELS.
        if message_level != TIP_LEVEL:
            level_index = LOG_LEVELS.index(self.level)
            if level_index > LOG_LEVELS.index(message_level):
                return

        message = str(message)
        if batch_id := _batch_id.get():
            message = f"[batchId={batch_id}] {message}"

        # Truncate message over 10MB, remove chunk from the middle
        if len(message) > MAX_MESSAGE_LENGTH:
            half_max_length = MAX_MESSAGE_LENGTH // 2
            truncated_amount = len(message) - MAX_MESSAGE_LENGTH
            truncation_note = f"\n...TRUNCATED {truncated_amount} CHARACTERS...\n"
            message = (
                message[:half_max_length] + truncation_note + message[-half_max_length:]
            )

        if os.environ.get("RUNPOD_ENDPOINT_ID"):
            log_json = {"requestId": job_id, "message": message, "level": message_level}
            print(json.dumps(log_json), flush=True)
            return

        if job_id:
            message = f"{job_id} | {message}"

        print(f"{message_level.ljust(7)}| {message}", flush=True)
        return

    def secret(self, name=None, secret=None, **kwargs):
        """Log a credential label without exposing its value or length.

        `secret_name=` remains accepted for compatibility with older callers.
        """
        if "secret_name" in kwargs:
            if name is not None:
                raise TypeError("Pass either name or secret_name, not both")
            name = kwargs.pop("secret_name")
        if kwargs:
            raise TypeError("Unexpected keyword argument to secret()")
        # Even a one-character value must be completely redacted. Do not call
        # str(secret): custom objects may reveal sensitive data or raise.
        self.info(f"{name}: [REDACTED]")

    def debug(self, message, request_id: Optional[str] = None):
        """
        debug log
        """
        self.log(message, "DEBUG", request_id)

    def info(self, message, request_id: Optional[str] = None):
        """
        info log
        """
        self.log(message, "INFO", request_id)

    def warn(self, message, request_id: Optional[str] = None):
        """
        warn log
        """
        self.log(message, "WARN", request_id)

    def error(self, message, request_id: Optional[str] = None):
        """
        error log
        """
        self.log(message, "ERROR", request_id)

    def tip(self, message):
        """
        tip log
        """
        self.log(message, TIP_LEVEL)

    def trace(self, message, request_id: Optional[str] = None):
        """
        trace log (buffered until flushed)
        """
        self.log(message, "TRACE", request_id)
