"""lazy control-plane client construction."""



def default_client(api: object | None = None):
    """return api when given, else a fresh AppsApiClient.

    the import is deferred so modules that only sometimes touch the
    control plane do not pull it in at import time.
    """
    if api is not None:
        return api
    from ..api import AppsApiClient

    return AppsApiClient()
