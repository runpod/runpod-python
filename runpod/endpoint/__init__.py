""" Allows endpoints to be imported as a module. """

from .asyncio.asyncio_runner import Endpoint as AsyncioEndpoint, Job as AsyncioJob
from .runner import Endpoint, Job

__all__ = [
    "AsyncioEndpoint",
    "AsyncioJob", 
    "Endpoint",
    "Job"
]
