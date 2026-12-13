"""Run a private, evaluation-scoped Anthropic Messages to Responses proxy."""
import json
import os
import secrets
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener


def openai_key():
    for name in ("V2W_OPENAI_API_KEY", "OPENAI_API_KEY"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    raise ValueError("Set OPENAI_API_KEY or V2W_OPENAI_API_KEY for evaluation")


def proxy_config(settings):
    model = settings["model"]
    return {
        "model_list": [{"model_name": model, "litellm_params": {
            "model": "openai/responses/" + model, "api_base": settings["base_url"],
            "api_key": "os.environ/OPENAI_API_KEY",
            "extra_body": {"reasoning": {"effort": settings["reasoning_effort"]},
                           "max_output_tokens": settings["max_output_tokens"]},
        }}],
        "litellm_settings": {"drop_params": True, "turn_off_message_logging": True},
        "general_settings": {"master_key": "os.environ/LITELLM_MASTER_KEY"},
    }


def proxy_address():
    if os.environ.get("V2W_CONTAINER_ENGINE") != "docker":
        return "127.0.0.1"
    # Linux Docker maps host.docker.internal to the default bridge gateway.
    # Bind only that interface so other host interfaces don't expose the proxy.
    bridge, = json.loads(subprocess.check_output(["docker", "network", "inspect", "bridge"], timeout=30))
    for network in bridge["IPAM"]["Config"]:
        gateway = network.get("Gateway")
        if gateway and ":" not in gateway:
            return gateway
    raise ValueError("Docker's default bridge needs an IPv4 gateway for the functional judge")


@contextmanager
def managed_proxy(python, settings, container_host):
    token = "sk-" + secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory(prefix="v2w-judge-") as directory, socket.socket() as listener:
        config = Path(directory) / "config.yaml"
        config.write_text(json.dumps(proxy_config(settings)))
        env = dict(os.environ, OPENAI_API_KEY=openai_key(), LITELLM_MASTER_KEY=token,
                   LITELLM_LOCAL_MODEL_COST_MAP="True", CONFIG_FILE_PATH=str(config),
                   PYTHONDONTWRITEBYTECODE="1")
        env.pop("PYTHONPATH", None)
        listener.bind((proxy_address(), 0))
        host, port = listener.getsockname()
        proc = subprocess.Popen(
            [python, "-m", "uvicorn", "litellm.proxy.proxy_server:app", "--fd", str(listener.fileno()),
             "--no-access-log"], pass_fds=(listener.fileno(),), cwd=directory, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            opener = build_opener(ProxyHandler({}))
            request = Request(f"http://{host}:{port}/v1/models", headers={"Authorization": "Bearer " + token})
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"LiteLLM exited during startup (code {proc.returncode})")
                try:
                    with opener.open(request, timeout=1) as response:
                        if settings["model"] in [row["id"] for row in json.load(response)["data"]]:
                            break
                except (URLError, TimeoutError):
                    pass
                time.sleep(0.25)
            else:
                raise RuntimeError("LiteLLM did not advertise the configured model within 120 seconds")
            yield f"http://{container_host}:{port}", token
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
