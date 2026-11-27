"""shared authentication and lightweight data-plane requests."""

import os
from typing import Any, Dict, Optional

from ..._lazy import LazyModule

from ...user_agent import APPS_USER_AGENT
from .http import raise_for_status

# deferred: aiohttp is only needed once a request is made
aiohttp = LazyModule("aiohttp")


def runtime_headers() -> Optional[Dict[str, str]]:
    from ..context import deployed_identity

    if deployed_identity() is None:
        return None
    endpoint = os.getenv("RUNPOD_ENDPOINT_ID")
    pod = os.getenv("RUNPOD_POD_ID")
    if os.getenv("RUNPOD_RUNTIME_KIND") == "task":
        endpoint = None
    if not endpoint and not pod:
        raise RuntimeError("production flash runtime source identity is missing")
    key = os.getenv("RUNPOD_AI_API_KEY" if endpoint else "RUNPOD_API_KEY")
    if not key or key != key.strip():
        raise RuntimeError("production flash runtime credential is missing")
    if (endpoint or pod) != (endpoint or pod).strip():
        raise RuntimeError("production flash runtime source identity is malformed")
    return {
        "Authorization": f"Bearer {key}",
        "X-RunPod-Endpoint-Id" if endpoint else "X-RunPod-Pod-Id": endpoint or pod,
    }


def validate_runtime_target(app_name: str, env_name: str) -> None:
    from ..context import deployed_identity

    identity = deployed_identity()
    if identity is not None and (app_name, env_name) != identity[:2]:
        raise ValueError(
            "deployed flash calls require the same app and environment as the worker"
        )


def api_key() -> str:
    key = os.getenv("RUNPOD_API_KEY")
    if not key:
        import runpod

        key = runpod.api_key
    if not key:
        raise RuntimeError(
            "no api key configured. run `rp login` or set RUNPOD_API_KEY."
        )
    return key


def endpoint_url_base() -> str:
    import runpod

    return runpod.endpoint_url_base.rstrip("/")


async def get_json(url: str, headers: Dict[str, str], timeout: float) -> Dict[str, Any]:
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(timeout=client_timeout) as session:
        async with session.get(
            url, headers={**headers, "User-Agent": APPS_USER_AGENT}
        ) as response:
            await raise_for_status(response)
            return await response.json()
