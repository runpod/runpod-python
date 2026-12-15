# Runpod CLI

Note: This CLI is not the same as runpodctl and provides a different set of features.

```bash
# Auth
rp login

# Flash apps
rp flash init my-app
rp flash dev main.py
rp flash deploy
rp flash app list
rp flash env list --app my-app
rp flash undeploy --app my-app

# SSH
rp ssh add          # add a key to your account
rp ssh list         # list account keys
rp ssh POD_ID       # open a terminal on a pod

# Pods
rp pod list
rp pod create
rp pod connect POD_ID

# Network volume files
rp volume upload VOLUME ./dataset datasets/dataset
rp volume download VOLUME outputs/ ./outputs

# Global volume files
rp volume upload --global VOLUME ./dataset datasets/dataset
rp volume ls --global VOLUME datasets/
```

## Overview

```bash
rp --help
```

### Authenticate

```bash
rp login                        # browser approval, then paste the key
rp login --api-key YOUR_KEY     # store a key directly
rp login --profile staging      # save browser credentials in a named profile
```

`rp login` opens the console to approve the request. After you approve, the console shows a new API key; paste it at the hidden prompt. The CLI checks the key before saving it.
`rp login` needs an interactive terminal. In CI or scripts, set `RUNPOD_API_KEY` or use `rp login --api-key`.

Credentials are stored in `~/.runpod/config.toml`.
Use `--profile NAME` with either login method to update only that profile; the default is `default`.
Set `RUNPOD_PROFILE=NAME` to select the profile for all commands and for `runpod` in Python; `--profile` overrides it, and `RUNPOD_API_KEY` overrides any stored profile.

### Flash apps

```bash
rp flash init my-app              # scaffold a project
rp flash dev main.py              # run a live development session
rp flash deploy                   # deploy the current project
rp flash app list                 # list deployed apps
rp flash env list --app my-app    # list an app's environments
rp flash undeploy --app my-app    # delete an environment's endpoints
```

App discovery imports modules synchronously. Keep blocking work inside an
entrypoint or a resource function; interrupt discovery if an import blocks.

Project discovery and remote imports are separate. In `rp flash dev`, a
remote `@app.task` call sends the task's defining module to the worker.
Discovery can import other project modules on your machine, but their source
files do not travel with that call. If a task raises `ModuleNotFoundError` for
a project module, keep small helpers in the task's module or install the
shared code on the worker as a Python package declared in the task's
`dependencies` (or included in its worker image).

For multi-file projects, `rp flash deploy` bundles project files from the
deployment directory. If a deployed task cannot import a project module,
check the build artifact with `rp flash deploy --build-only` and confirm the
module is included by your `.gitignore` and `.runpodignore` rules.

On Ctrl-C, a dev session waits for its running local entrypoint to finish before
deleting endpoints. Blocking entrypoint code can delay shutdown. Cleanup failures
exit with an error and report the endpoint IDs that still need deletion.

### Network volume files

```bash
rp volume upload VOLUME ./model.safetensors models/
rp volume upload VOLUME ./dataset datasets/dataset
rp volume download VOLUME models/model.safetensors
rp volume download VOLUME outputs/ ./outputs
```

Transfers use the volume's S3-compatible API, so they need S3 API keys
(separate from the API key): set `RUNPOD_S3_ACCESS_KEY` and
`RUNPOD_S3_SECRET_KEY`, pass `--s3-access-key` / `--s3-secret-key`, or save
`s3_access_key` / `s3_secret_key` in `~/.runpod/config.toml`. The CLI prompts
for missing keys and offers to save them. You can omit `VOLUME` in an
interactive session to pick a volume from a list. The
volume must be in a [datacenter with the S3 API](https://docs.runpod.io/storage/s3-api).
`VOLUME` is the volume's ID or name, looked up with your API key.

To resume an interrupted transfer, run the same command again. Files that
are unchanged (same size, destination not older) are skipped, a large upload
reuses the parts it already sent, and a large download keeps its finished
chunks in `<name>.rpdownload`. `--force` transfers every file. Parts of an
upload that is never resumed stay in the volume's hidden `.s3compat_uploads`
folder and count toward its size.

The same transfers are available from Python:

```python
from runpod import NetworkVolume

volume = NetworkVolume("my-volume")
volume.upload("./dataset", "datasets/dataset")
volume.download("outputs/", "./outputs")
```

### Global volume files

```bash
rp volume upload --global VOLUME ./dataset datasets/dataset
rp volume download --global VOLUME outputs/ ./outputs
rp volume ls --global VOLUME datasets/
rp volume ls --global VOLUME --recursive
rp volume rm --global VOLUME datasets/old.bin
rp volume rm --global VOLUME datasets/ --recursive --yes
```

Global volumes need only your API key. Each upload or download gets a
short-lived S3 session token for the volume, renewed before it expires, and
runs through the same transfers as network volumes: unchanged files are
skipped, and re-running an interrupted transfer resumes it. `ls` lists one
folder level, or with `--recursive` every file under a path; `rm --recursive`
deletes a folder and everything in it. Add `--json` to any of these
commands for output that scripts can read.

```python
from runpod import GlobalVolume

volume = GlobalVolume("my-volume")
volume.upload("./dataset", "datasets/dataset")
volume.download("outputs/", "./outputs")
```
