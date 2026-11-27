""" Allows for the import of all modules in the utils directory. """

import importlib

# resolved on first access (PEP 562): rp_download and rp_upload pull in
# requests, tqdm and the ssrf guard, which workers that never download or
# upload files should not pay for at import time.
_LAZY_ATTRS = {
    "download_files_from_urls": "runpod.serverless.utils.rp_download",
    "upload_file_to_bucket": "runpod.serverless.utils.rp_upload",
    "upload_in_memory_object": "runpod.serverless.utils.rp_upload",
    "VolumeCache": "runpod.serverless.utils.rp_volume_cache",
}

__all__ = list(_LAZY_ATTRS)


def __getattr__(name):
    module_path = _LAZY_ATTRS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_path), name)
    globals()[name] = value
    return value
