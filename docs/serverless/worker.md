# The Serverless Worker

Both Runpod official endpoints as well as custom-built endpoints function by means of a worker that fetches available jobs, passes them into a handler and then returns the output.

A worker entry point is a python file containing the command `runpod.serverless.start(config)`. A minimal worker file is shown below:

```python
import runpod

def handler(job):
    # Handle the job and return the output
    return {"output": "Job completed successfully"}

runpod.serverless.start({"handler": handler})
```

## config

The `config` parameter is a dictionary containing the following keys:

| Key               | Type       | Description                                                        |
|-------------------|------------|--------------------------------------------------------------------|
| `handler`         | `function` | The handler function called with each job input.                   |
| `prestart_timeout`| `number`   | Optional deadline in seconds for all registered prestart hooks.    |
| `take_ahead`      | `int`      | Optional number of extra jobs to request after a full batch. Defaults to `RUNPOD_TAKE_AHEAD`, or `0` (off). |

### handler

The handler function can either have a standard return or be a generator function. If the handler is a generator function, it will be called with the job input and the generator will be iterated over until it is exhausted.

## Prestart hooks

Queue-based workers can register startup work that must finish before the
handler receives jobs. Hooks run once per worker process, sequentially in registration order.

```python
import runpod

model = None

@runpod.serverless.register_prestart_hook
def load_model():
    global model
    model = load_weights()

def handler(job):
    return model(job["input"])

runpod.serverless.start({
    "handler": handler,
    "prestart_timeout": 600,
})
```

Support depends on the runtime mode:

| Mode | Support | Behavior |
|------|---------|----------|
| Production queue | Full | Queue job intake runs concurrently with prestart. Handlers run after prestart finished. Prestart failure is attached to held requests. |
| Local test input | Supported | Hooks run before the synthetic request. |
| Hosted development API | Supported with `--rp_api_concurrency 1` | FastAPI lifespan runs hooks before serving. One Uvicorn worker keeps startup state and the handler in the same process. |
| Realtime | Unsupported | Realtime has separate worker cardinality, readiness, and persistent-connection failure semantics that this hook contract does not define. |
| Load-balanced endpoints | Not applicable | These images own their HTTP server lifecycle and do not start through this SDK worker entrypoint. |

If shutdown begins while a claimed request waits for prestart, that request
fails with `prestart_cancelled`.

## Take-ahead

When a job take returns a full batch, a busy worker can request up to
`take_ahead` extra jobs while its current jobs run. This overlaps the next
job-take round trip with work. It is disabled by default:

```python
runpod.serverless.start({"handler": handler, "take_ahead": 8})
```

Set `RUNPOD_TAKE_AHEAD` instead to configure it through the endpoint
environment. A worker keeps held jobs even if another worker becomes free,
so enable take-ahead when throughput matters more than spreading a deep queue
across workers. Stop signals still apply to held jobs. Take-ahead is disabled
when `refresh_worker` is set; don't combine it with handlers that return
`refresh_worker`.

## Failure logs

When a prestart hook fails, the SDK can attach its `stdout`/`stderr` to the
reported failure as `logs`. Handler failure logs require explicit opt-in:

| Value | Behavior |
|-------|----------|
| `auto` (default) | Capture prestart failures when hooks are registered. |
| `all` | Capture prestart and handler failures. |
| `off` | Never capture. |

Capture replaces `sys.stdout`/`sys.stderr` at worker startup, so it sees direct
stream writes made within an enabled hook or handler capture. It does not see
child processes, log handlers created before startup, or threads your code
starts directly (`asyncio.to_thread` is captured).

## Worker Refresh

For more complex operations where you are downloading files or making changes to the worker, it can be beneficial to refresh the worker between jobs. This can be accomplished by enabling a `refresh_worker` worker flag in one of two ways:

   1. Enable on start with `runpod.serverless.start({"handler": handler, "refresh_worker": True})`, this will refresh the worker after every job return, even if the handler raises an error.

        Example:

        ```python
        from runpod.serverless import start

        def handler(job):
            # Handle the job and return the output
            return {"output": "Job completed successfully"}

        start({"handler": handler, "refresh_worker": True})
        ```

   2. Return `refresh_worker=True` as a top-level dictionary key in the handler return. This can selectively be used to refresh the worker based on the job return.

        Example:

        ```python
        def handler_with_selective_refresh(job):
            if job["input"].get("refresh", False):
                # Handle the job and return the output with refresh_worker flag
                return {"output": "Job completed successfully", "refresh_worker": True}
            else:
                # Handle the job and return the output
                return {"output": "Job completed successfully"}
        ```

## Stopping Individual Jobs

A worker can process more than one job concurrently. When a single request is cancelled, expires, or times out, the Runpod server signals the worker to stop just that request without affecting the worker's other in-progress jobs. The worker continuously polls a dedicated stop channel; the server is expected to hold each request open (long-poll) until a stop signal is available or the poll times out. When a signal arrives, the worker cancels the task running the matching job, so a stopped job no longer consumes worker time.

No handler changes are required to support this. Async handlers that hold resources can perform cleanup by catching `asyncio.CancelledError`, but they **must re-raise** it after cleaning up. Swallowing the cancellation makes the worker report the job as completed instead of stopped.

Sync handlers run on the worker's event loop, so a stop signal cannot interrupt them. The stop takes effect once the handler returns.

### Stopped Jobs and `refresh_worker`

If the worker starts with `refresh_worker` set in its config, a stopped job refreshes the worker the same way a finished job does. The worker stops taking new jobs and asks the server to replace it. A job stopped on a worker without `refresh_worker` does not refresh it; the worker goes on to its next job.

A per-job `refresh_worker` flag in the handler's return value cannot apply here, because a stopped handler never returns.

### Cleaning Up Subprocesses

Cancelling the handler's task does not stop processes the handler started. The direct child of `asyncio.create_subprocess_exec` is killed only when its transport is closed or garbage collected, and its own children are never touched. They keep running into the next job on the same worker.

Handlers that start subprocesses must kill the whole process group when cancelled. Start the child in its own session so that it leads a new process group, then kill that group and reap the child before re-raising:

```python
import asyncio
import os
import signal


async def handler(job):
    proc = await asyncio.create_subprocess_exec(
        "python", "train.py", job["input"]["config"],
        start_new_session=True,  # child leads its own process group
    )
    try:
        await proc.wait()
    except asyncio.CancelledError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # the group already exited
        await proc.wait()  # reap the child so it does not linger as a zombie
        raise
    return {"returncode": proc.returncode}
```

`os.killpg` reaches only processes that stay in the group. A grandchild that calls `setsid` itself escapes it; for those workloads, set `refresh_worker` so that a stopped job replaces the worker.

## See Also

- [Worker Fitness Checks](./worker_fitness_checks.md) - Validate your worker environment at startup
- [Local Testing](./local_testing.md) - Test your worker locally before deployment
- [Realtime API](./worker_realtime.md) - Build realtime endpoints with streaming responses
