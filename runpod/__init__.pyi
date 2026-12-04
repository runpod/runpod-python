from runpod.api.ctl_commands import (
    create_container_registry_auth as create_container_registry_auth,
    create_endpoint as create_endpoint,
    create_pod as create_pod,
    create_template as create_template,
    delete_container_registry_auth as delete_container_registry_auth,
    get_endpoints as get_endpoints,
    get_gpu as get_gpu,
    get_gpus as get_gpus,
    get_pod as get_pod,
    get_pods as get_pods,
    get_user as get_user,
    resume_pod as resume_pod,
    stop_pod as stop_pod,
    terminate_pod as terminate_pod,
    update_container_registry_auth as update_container_registry_auth,
    update_endpoint_template as update_endpoint_template,
    update_user_settings as update_user_settings,
)
from runpod.auth.credentials import (
    check_credentials as check_credentials,
    get_credentials as get_credentials,
    set_credentials as set_credentials,
)
from runpod.endpoint import (
    AsyncioEndpoint as AsyncioEndpoint,
    AsyncioJob as AsyncioJob,
    Endpoint as Endpoint,
)
from runpod.apps import (
    Api as Api,
    App as App,
    DataCenter as DataCenter,
    EndpointNotFound as EndpointNotFound,
    GlobalVolume as GlobalVolume,
    Job as Job,
    Model as Model,
    NetworkVolume as NetworkVolume,
    Queue as Queue,
    Task as Task,
    Secret as Secret,
    Volume as Volume,
    is_local as is_local,
    local_entrypoint as local_entrypoint,
)
from runpod.apps.gpu import (
    CpuInstanceType as CpuInstanceType,
    GpuGroup as GpuGroup,
    GpuType as GpuType,
)
from runpod.apps.markers import (
    delete as delete,
    get as get,
    init as init,
    patch as patch,
    post as post,
    put as put,
)
from runpod._logger import (
    RunPodLogger as RunPodLogger,
)
from runpod import (
    serverless as serverless,
)

from runpod.version import __version__ as __version__

_LAZY_ATTRS: dict[str, str]
__all__: list[str]
DEFAULT_PROFILE: str
SSH_KEY_PATH: str
profile: str
api_key: str | None
endpoint_url_base: str
_initial_endpoint_url_base: str

def _selected_profile() -> str: ...
def _load_api_key() -> str | None: ...
