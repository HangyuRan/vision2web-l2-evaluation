"""Observe upstream evaluation failures while keeping provider response text and keys private."""
import asyncio
import json
import os
from openai_adapter import ResponsesAdapter
from proxy import openai_key


def functional_error(returncode, stdout, stderr):
    try:
        response = json.loads(stdout)
    except ValueError:
        response = {}
    if not isinstance(response, dict):
        response = {}
    if returncode == 0 and not response.get("is_error"):
        return None
    description = (str(response.get("result", stdout)) + " " + stderr).lower()
    indicators = ("api error", "invalid api key", "authentication_error", "rate_limit",
                  "rate limit", "connection error", "unauthorized", "overloaded_error")
    if response.get("api_error_status") or any(word in description for word in indicators):
        return "functional_api_error"
    return "functional_execution_error"


def make_engine(datasets, output, image, judges, proxy):
    from vision2web.core.config import Config
    from vision2web.core.sandbox import SandboxManager
    from vision2web.core.utils import build_claude_code_env
    from vision2web.evaluation.engine import EvaluationEngine
    from vision2web.evaluation.functional_tester import FunctionalTester

    class CheckedSandbox(SandboxManager):
        async def copy_to_container(self, *args, **kwargs):
            if not await super().copy_to_container(*args, **kwargs):
                raise RuntimeError("Workspace transfer failed")
            return True

        async def start_container(self, workspace):
            if not await super().start_container(workspace):
                raise RuntimeError("Container startup or workspace transfer failed")
            return True

    class CheckedEngine(EvaluationEngine):
        async def _wait_for_port(self, container_id, **kwargs):
            ready = await super()._wait_for_port(container_id, **kwargs)
            if not ready:
                # A missing container, curl or staged launch script is an evaluator fault.
                p = await asyncio.create_subprocess_exec(
                    "docker", "exec", container_id, "sh", "-c", "command -v curl && test -f /workspace/start.sh",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                if await p.wait():
                    raise RuntimeError("Deployment check could not execute in the sandbox")
            return ready

    class RecordedFunctionalTester(FunctionalTester):
        async def run_workflow(self, **kwargs):
            index = str(kwargs["workflow_idx"])
            self.current_workflow = index
            try:
                return await super().run_workflow(**kwargs)
            except Exception:
                self.errors.setdefault(index, "functional_execution_error")
                raise

        async def _invoke_claude(self, prompt, container_id):
            # Inherit values by name in docker exec so credentials never appear in argv/logs.
            values = build_claude_code_env(self.base_url, self.api_key, self.model,
                                           reasoning_effort=functional["reasoning_effort"],
                                           max_output_tokens=functional["max_output_tokens"])
            values["DISABLE_NON_ESSENTIAL_MODEL_CALLS"] = "1"
            flags = [arg for name in values for arg in ("-e", name)]
            proc = await asyncio.create_subprocess_exec(
                "docker", "exec", "-w", "/workspace", *flags, container_id,
                "claude", "--print", "--model", self.model, "--dangerously-skip-permissions",
                "--output-format", "json", "-p", prompt, env={**os.environ, **{k: str(v) for k, v in values.items()}},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=functional["workflow_timeout_seconds"])
            except asyncio.TimeoutError:
                self.errors[self.current_workflow] = "functional_timeout"
                # Terminate the session inside the container before the next workflow starts.
                stop = await asyncio.create_subprocess_exec(
                    "docker", "exec", container_id, "pkill", "-KILL", "-x", "claude",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=20)
                except asyncio.TimeoutError:
                    stop.kill()
                    await stop.wait()
                if proc.returncode is None:
                    proc.kill()
                await proc.communicate()
                return 124
            error = functional_error(proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace"))
            if error:
                self.errors[self.current_workflow] = error
            return proc.returncode

    config = Config()
    config.datasets_dir = datasets
    config.results_dir = output
    config.sandbox.image = image
    functional = judges["functional"]
    options = config.evaluation
    options.api_key = openai_key()
    options.base_url = judges["visual"]["base_url"]
    options.visual_model = judges["visual"]["model"]
    options.functional_base_url, options.functional_api_key = proxy
    options.functional_model = judges["functional"]["model"]

    engine = CheckedEngine(config)
    engine.sandbox_manager = CheckedSandbox(image, config.sandbox.workspace_dir, config.sandbox.user)
    engine.functional_tester = RecordedFunctionalTester(
        model=options.functional_model, api_key=options.functional_api_key, base_url=options.functional_base_url,
        window_width=options.window_width, window_height=options.window_height)
    engine.functional_tester.errors = {}
    engine.visual_scorer.client = ResponsesAdapter(engine.visual_scorer.client, judges["visual"])
    return engine
