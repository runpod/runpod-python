"""Shared requests.Session for the management API (graphql and rest).

One session keeps a pooled keep-alive connection to the API host, so repeated
calls skip the TCP and TLS handshake. The API key is a mutable global and may
be overridden per call, so it is never stored on the session: every request
builds its own headers.
"""

import os
import threading
from typing import Optional

import requests

_lock = threading.Lock()
_session: Optional[requests.Session] = None


def shared_requests_session() -> requests.Session:
    """return the process-wide session, creating it on first use."""
    global _session  # pylint: disable=global-statement
    session = _session
    if session is not None:
        return session
    with _lock:
        if _session is None:
            _session = requests.Session()
        return _session


def _discard_session_in_child() -> None:
    """a forked child must not share the parent's pooled sockets."""
    global _session, _lock  # pylint: disable=global-statement
    _lock = threading.Lock()
    _session = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_discard_session_in_child)
