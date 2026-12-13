"""Exercise local reload with a real worker process and HTTP requests."""

import os
import socket
import subprocess
import sys
import time

import pytest
import requests


@pytest.mark.parametrize("reload_enabled", [True, False])
def test_handler_edit_with_and_without_reload(tmp_path, reload_enabled):
    worker = tmp_path / "worker.py"

    def write_handler(value):
        worker.write_text(
            "import runpod\n"
            "if __name__ == '__main__':\n"
            f"    label = {value!r}\n"
            "    def handler(job):\n"
            "        return label\n"
            "    runpod.serverless.start({'handler': handler})\n",
            encoding="utf-8",
        )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    write_handler("before")
    command = [
        sys.executable,
        str(worker),
        "--rp_serve_api",
        "--rp_api_host",
        "127.0.0.1",
        "--rp_api_port",
        str(port),
    ]
    if reload_enabled:
        command.append("--rp-serve-reload")
    url = f"http://127.0.0.1:{port}/runsync"
    log_path = tmp_path / "worker.log"
    env = dict(os.environ)
    for name in (
        "RUNPOD_REALTIME_PORT",
        "RUNPOD_ENDPOINT_ID",
        "RUNPOD_WEBHOOK_GET_JOB",
    ):
        env.pop(name, None)

    with log_path.open("w", encoding="utf-8") as log_file:
        with subprocess.Popen(
            command, cwd=tmp_path, env=env, stdout=log_file, stderr=log_file
        ) as worker_process:

            def wait_for_output(expected, timeout=15):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline and worker_process.poll() is None:
                    try:
                        response = requests.post(url, json={"input": {}}, timeout=0.5)
                        if response.ok and response.json().get("output") == expected:
                            return
                    except requests.RequestException:
                        pass
                    time.sleep(0.1)
                pytest.fail(log_path.read_text(encoding="utf-8"))

            try:
                wait_for_output("before")
                write_handler("after edit")
                if not reload_enabled:
                    time.sleep(1.5)
                wait_for_output("after edit" if reload_enabled else "before")
            finally:
                worker_process.terminate()
                try:
                    worker_process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    worker_process.kill()
