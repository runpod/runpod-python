"""Shared requests.Session for the management API (graphql and rest).

One session keeps a pooled keep-alive connection to the API host, so repeated
calls skip the TCP and TLS handshake. The API key is a mutable global and may
be overridden per call, so it is never stored on the session: every request
builds its own headers.

For the same reason the session keeps no cookies: a cookie the API or a proxy
sets for one key must never be sent with another. The pool is sized for
threaded callers; requests' default of 10 connections per host would discard
and reopen connections under modest concurrency.
"""

import os
import threading
from http.cookiejar import DefaultCookiePolicy
from typing import Optional

import requests
from requests.adapters import HTTPAdapter

POOL_MAXSIZE = 64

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
            _session = _new_session()
        return _session


def _new_session() -> requests.Session:
    session = requests.Session()
    session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    adapter = HTTPAdapter(pool_maxsize=POOL_MAXSIZE)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _discard_session_in_child() -> None:
    """a forked child must not share the parent's pooled sockets."""
    global _session, _lock  # pylint: disable=global-statement
    _lock = threading.Lock()
    _session = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_discard_session_in_child)
