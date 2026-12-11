"""Start command for e2e workers running the PR's runpod-python.

Kept apart from e2e_provisioner so it can be unit-tested without the
provisioning dependencies.

runpod/mock-worker ships Python 3.10, below the SDK's floor, so pip there
refuses to install the PR build. The command installs uv, creates a venv on
WORKER_PYTHON (uv downloads it if the image lacks it), installs the PR build
into it and runs the handler with that venv active.
"""

DEFAULT_CMD = "python -u /handler.py"

# Oldest Python the SDK supports (pyproject requires-python); e2e runs on it.
WORKER_PYTHON = "3.11"
WORKER_VENV = "/opt/e2e-venv"
SDK_REPO_URL = "https://github.com/runpod/runpod-python"


def build_docker_args(base_docker_args: str, git_ref: str | None) -> str:
    """Build dockerArgs that run the handler on the PR's runpod-python.

    Without git_ref the handler command runs unchanged. base_docker_args
    replaces the default handler command (e.g. for generator handlers).
    """
    cmd = base_docker_args or DEFAULT_CMD
    if not git_ref:
        return cmd

    steps = [
        "apt-get update",
        "apt-get install -y git",
        "pip install uv --no-cache-dir",
        f"uv venv --python {WORKER_PYTHON} {WORKER_VENV}",
        f". {WORKER_VENV}/bin/activate",
        f"uv pip install git+{SDK_REPO_URL}@{git_ref}",
        cmd,
    ]
    return '/bin/bash -c "' + " && ".join(steps) + '"'
