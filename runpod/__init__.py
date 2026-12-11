"""Allows runpod to be imported as a module."""

import importlib
import logging
import os
from typing import TYPE_CHECKING

# early serverless-worker startup gate (fitness/hardware checks). safe to
# call at import time: it no-ops outside eligible worker processes and
# defers the heavy fitness imports internally, so `import runpod` stays
# light and the lazy surface below is preserved.
from ._startup import run_import_checks

run_import_checks()

from .version import __version__  # noqa: E402 - must follow the startup import checks

# public names resolved on first access (PEP 562). keeping the top-level
# import light means `import runpod` (and the deployed worker that does
# it) pulls only what it actually touches, not the whole sdk/cli closure.
_LAZY_ATTRS = {
    # api control-plane commands
    "create_container_registry_auth": "runpod.api.ctl_commands",
    "create_endpoint": "runpod.api.ctl_commands",
    "create_pod": "runpod.api.ctl_commands",
    "create_template": "runpod.api.ctl_commands",
    "delete_container_registry_auth": "runpod.api.ctl_commands",
    "get_endpoints": "runpod.api.ctl_commands",
    "get_gpu": "runpod.api.ctl_commands",
    "get_gpus": "runpod.api.ctl_commands",
    "get_pod": "runpod.api.ctl_commands",
    "get_pods": "runpod.api.ctl_commands",
    "get_user": "runpod.api.ctl_commands",
    "resume_pod": "runpod.api.ctl_commands",
    "stop_pod": "runpod.api.ctl_commands",
    "terminate_pod": "runpod.api.ctl_commands",
    "update_container_registry_auth": "runpod.api.ctl_commands",
    "update_endpoint_template": "runpod.api.ctl_commands",
    "update_user_settings": "runpod.api.ctl_commands",
    # config helpers
    "check_credentials": "runpod.cli.groups.config.functions",
    "get_credentials": "runpod.cli.groups.config.functions",
    "set_credentials": "runpod.cli.groups.config.functions",
    # endpoint clients
    "AsyncioEndpoint": "runpod.endpoint",
    "AsyncioJob": "runpod.endpoint",
    "Endpoint": "runpod.endpoint",
    # apps surface
    "Api": "runpod.apps",
    "App": "runpod.apps",
    "DataCenter": "runpod.apps",
    "EndpointNotFound": "runpod.apps",
    "GlobalVolume": "runpod.apps",
    "Job": "runpod.apps",
    "Model": "runpod.apps",
    "NetworkVolume": "runpod.apps",
    "Queue": "runpod.apps",
    "Task": "runpod.apps",
    "Secret": "runpod.apps",
    "Volume": "runpod.apps",
    "is_local": "runpod.apps",
    "local_entrypoint": "runpod.apps",
    "CpuInstanceType": "runpod.apps.gpu",
    "GpuGroup": "runpod.apps.gpu",
    "GpuType": "runpod.apps.gpu",
    "delete": "runpod.apps.markers",
    "get": "runpod.apps.markers",
    "init": "runpod.apps.markers",
    "patch": "runpod.apps.markers",
    "post": "runpod.apps.markers",
    "put": "runpod.apps.markers",
    # logger
    "RunPodLogger": "runpod._logger",
    # submodules
    "cli": "runpod.cli",
    "serverless": "runpod.serverless",
}

# type checkers cannot see through __getattr__; mirror the lazy table so
# consumers get real definitions (tests/test_init_typing.py keeps it in sync)
if TYPE_CHECKING:
    from runpod import (
        cli as cli,
    )
    from runpod import (
        serverless as serverless,
    )
    from runpod._logger import (
        RunPodLogger as RunPodLogger,
    )
    from runpod.api.ctl_commands import (
        create_container_registry_auth as create_container_registry_auth,
    )
    from runpod.api.ctl_commands import (
        create_endpoint as create_endpoint,
    )
    from runpod.api.ctl_commands import (
        create_pod as create_pod,
    )
    from runpod.api.ctl_commands import (
        create_template as create_template,
    )
    from runpod.api.ctl_commands import (
        delete_container_registry_auth as delete_container_registry_auth,
    )
    from runpod.api.ctl_commands import (
        get_endpoints as get_endpoints,
    )
    from runpod.api.ctl_commands import (
        get_gpu as get_gpu,
    )
    from runpod.api.ctl_commands import (
        get_gpus as get_gpus,
    )
    from runpod.api.ctl_commands import (
        get_pod as get_pod,
    )
    from runpod.api.ctl_commands import (
        get_pods as get_pods,
    )
    from runpod.api.ctl_commands import (
        get_user as get_user,
    )
    from runpod.api.ctl_commands import (
        resume_pod as resume_pod,
    )
    from runpod.api.ctl_commands import (
        stop_pod as stop_pod,
    )
    from runpod.api.ctl_commands import (
        terminate_pod as terminate_pod,
    )
    from runpod.api.ctl_commands import (
        update_container_registry_auth as update_container_registry_auth,
    )
    from runpod.api.ctl_commands import (
        update_endpoint_template as update_endpoint_template,
    )
    from runpod.api.ctl_commands import (
        update_user_settings as update_user_settings,
    )
    from runpod.apps import (
        Api as Api,
    )
    from runpod.apps import (
        App as App,
    )
    from runpod.apps import (
        DataCenter as DataCenter,
    )
    from runpod.apps import (
        EndpointNotFound as EndpointNotFound,
    )
    from runpod.apps import (
        GlobalVolume as GlobalVolume,
    )
    from runpod.apps import (
        Job as Job,
    )
    from runpod.apps import (
        Model as Model,
    )
    from runpod.apps import (
        NetworkVolume as NetworkVolume,
    )
    from runpod.apps import (
        Queue as Queue,
    )
    from runpod.apps import (
        Secret as Secret,
    )
    from runpod.apps import (
        Task as Task,
    )
    from runpod.apps import (
        Volume as Volume,
    )
    from runpod.apps import (
        is_local as is_local,
    )
    from runpod.apps import (
        local_entrypoint as local_entrypoint,
    )
    from runpod.apps.gpu import (
        CpuInstanceType as CpuInstanceType,
    )
    from runpod.apps.gpu import (
        GpuGroup as GpuGroup,
    )
    from runpod.apps.gpu import (
        GpuType as GpuType,
    )
    from runpod.apps.markers import (
        delete as delete,
    )
    from runpod.apps.markers import (
        get as get,
    )
    from runpod.apps.markers import (
        init as init,
    )
    from runpod.apps.markers import (
        patch as patch,
    )
    from runpod.apps.markers import (
        post as post,
    )
    from runpod.apps.markers import (
        put as put,
    )
    from runpod.cli.groups.config.functions import (
        check_credentials as check_credentials,
    )
    from runpod.cli.groups.config.functions import (
        get_credentials as get_credentials,
    )
    from runpod.cli.groups.config.functions import (
        set_credentials as set_credentials,
    )
    from runpod.endpoint import (
        AsyncioEndpoint as AsyncioEndpoint,
    )
    from runpod.endpoint import (
        AsyncioJob as AsyncioJob,
    )
    from runpod.endpoint import (
        Endpoint as Endpoint,
    )

# eagerly-defined names that are computed on first read instead of at import
_DEFERRED_ATTRS = ("api_key",)

# lazy names resolve through __getattr__, so __all__ derives from the
# lazy table plus the eagerly-defined module attributes
__all__ = [
    *_LAZY_ATTRS,
    "__version__",
    "SSH_KEY_PATH",
    "profile",
    *_DEFERRED_ATTRS,
    "endpoint_url_base",
]


DEFAULT_PROFILE = "default"


def _selected_profile() -> str:
    """credential profile in ~/.runpod/config.toml to use.

    set RUNPOD_PROFILE to pick a named profile (saved with
    `rp login --profile NAME`); unset or blank means "default".
    """
    return os.environ.get("RUNPOD_PROFILE", "").strip() or DEFAULT_PROFILE


def _load_api_key():
    """resolve the api key from the environment, then stored credentials.

    the credential lookup is deferred (and tolerant of a missing cli
    dependency closure) so a bare `import runpod` never drags in the
    config/cli modules; the deployed worker gets its key from the env.
    """
    key = os.environ.get("RUNPOD_API_KEY")
    if key:
        return key
    try:
        creds = importlib.import_module(
            "runpod.cli.groups.config.functions"
        ).get_credentials(profile)
    except Exception:  # noqa: BLE001 - no stored key is a valid state
        return None
    return creds.get("api_key") if creds else None


def __getattr__(name):
    if name == "schedule":
        raise AttributeError(
            "recurring schedules are not supported by the runpod api. "
            "use an external scheduler to invoke a deployed queue function with .spawn()."
        )
    if name == "api_key":
        # resolved on first read so a bare import never touches the credential
        # store (and its toml parsers); assigning runpod.api_key still works
        # because the assignment lands in module globals and bypasses this hook.
        # setdefault keeps a key another thread assigned while this one was
        # reading the credential store.
        return globals().setdefault("api_key", _load_api_key())
    module_path = _LAZY_ATTRS.get(name)
    if module_path is None:
        raise AttributeError(f"module 'runpod' has no attribute {name!r}")
    module = importlib.import_module(module_path)
    value = module if module_path == f"runpod.{name}" else getattr(module, name)
    globals()[name] = value
    return value


def __dir__():
    # list lazy and deferred names without resolving them
    return sorted(set(globals()) | set(_LAZY_ATTRS) | set(_DEFERRED_ATTRS))


# importlib.reload(runpod) re-executes this module in the same namespace; drop
# a previously resolved key so the reload picks up the current environment
globals().pop("api_key", None)

# ------------------------------- Config Paths ------------------------------- #
SSH_KEY_PATH = os.path.expanduser("~/.runpod/ssh")

profile = _selected_profile()  # pylint: disable=invalid-name

endpoint_url_base = os.environ.get(
    "RUNPOD_ENDPOINT_BASE_URL", "https://api.runpod.ai/v2"
)  # pylint: disable=invalid-name


# --------------------------- Force Logging Levels --------------------------- #
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("paramiko").setLevel(logging.WARNING)
logging.getLogger("uvicorn").setLevel(logging.WARNING)
