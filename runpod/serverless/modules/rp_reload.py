"""Restart the local API worker when its Python source changes."""

import os
import signal
import subprocess
import sys
from pathlib import Path

from runpod.apps.watch import FileWatcher


def run_reload() -> None:
    entrypoint = getattr(sys.modules["__main__"], "__file__", None)
    if not entrypoint or not Path(entrypoint).is_file():
        raise SystemExit("--rp-serve-reload requires a Python entry point")

    watcher = FileWatcher([Path(entrypoint).resolve().parent])
    command = [sys.executable, *sys.orig_argv[1:]]
    env = {**os.environ, "RUNPOD_LOCAL_RELOAD_CHILD": "1"}

    def stop(signum, _frame):
        raise SystemExit(128 + signum)

    previous_handler = signal.signal(signal.SIGTERM, stop)
    try:
        while True:
            child = subprocess.Popen(command, env=env)
            try:
                while not watcher.wait_for_change(timeout=0.5):
                    if child.poll() is not None:
                        raise SystemExit(child.returncode)
            finally:
                if child.poll() is None:
                    child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
    finally:
        signal.signal(signal.SIGTERM, previous_handler)
