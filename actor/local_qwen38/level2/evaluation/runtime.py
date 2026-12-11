"""Observe upstream evaluation failures while keeping provider response text and keys private."""
import asyncio
import errno
import json
import os
import socket
from pathlib import Path
from openai_adapter import ResponsesAdapter
from proxy import openai_key
from scheduler import atomic_json


def functional_error(returncode, stdout, stderr):
    try:
        response = json.loads(stdout)
    except ValueError:
        response = {}
    if not isinstance(response, dict):
        response = {}
    if returncode == 0 and response.get("is_error") is False and not response.get("api_error_status"):
        return None
    description = (str(response.get("result", stdout)) + " " + stderr).lower()
    indicators = ("api error", "invalid api key", "authentication_error", "rate_limit",
                  "rate limit", "connection error", "unauthorized", "overloaded_error")
    if response.get("api_error_status") or any(word in description for word in indicators):
        return "functional_api_error"
    return "functional_execution_error"


def failure_hint(text):
    """Persist only known diagnostic categories, never raw provider/CLI text."""
    text = text.lower()
    for hint, signals in (
        ("task_limit", ("resource temporarily unavailable", "pthread_create", "eagain", "newosproc",
                        "unavailable thread resources", "failed to create a thread")),
        ("storage_full", ("no space left", "disk quota exceeded")),
        ("out_of_memory", ("cannot allocate memory", "out of memory")),
        ("container_name_in_use", ("name is already in use", "name is in use")),
        ("dependency_network", ("enotfound", "econnrefused", "eai_again", "enetunreach")),
        ("missing_executable", ("command not found", "executable file not found")),
        ("timeout", ("command timed out",)),
    ):
        if any(signal in text for signal in signals):
            return hint
    return "unknown"


def pid_denials(pid=None):
    """Read the sandbox leaf counter, or host counters up to the limiting ancestor."""
    counters = {}
    try:
        task = pid or "self"
        group = next(line[3:] for line in Path(f"/proc/{task}/cgroup").read_text().splitlines()
                     if line.startswith("0::/"))
        root = Path("/sys/fs/cgroup")
        directory = root / group.lstrip("/")
        for path in ((directory,) if pid else (directory, *directory.parents)):
            if path == root or not path.is_relative_to(root):
                break
            events = path / "pids.events"
            if events.is_file() and (path == directory or (path / "pids.max").read_text().strip() != "max"):
                counters[str(path)] = int(dict(line.split() for line in events.read_text().splitlines())["max"])
    except (OSError, StopIteration, KeyError, ValueError):
        pass
    return counters


def make_engine(datasets, output, image, judges, proxy):
    from vision2web.core.config import Config
    from vision2web.core.sandbox import SandboxManager
    from vision2web.core.utils import build_claude_code_env, evaluation_command
    from vision2web.evaluation.engine import EvaluationEngine
    from vision2web.evaluation.functional_tester import FunctionalTester

    class CheckedSandbox(SandboxManager):
        async def _exec_docker_command(self, cmd, error_msg, timeout=None):
            code, stdout, stderr = await super()._exec_docker_command(cmd, error_msg, timeout)
            if code:
                raise RuntimeError(f"docker {cmd[1]} failed (exit {code}, {failure_hint(stderr)})")
            return code, stdout, stderr

        async def start_container(self, workspace):
            container_id = self.get_container_id(workspace)
            await self._exec_docker_command(["docker", "start", container_id], "start", timeout=120)
            if os.environ.get("V2W_CONTAINER_ENGINE") == "podman":
                _, pid, _ = await self._exec_docker_command(
                    ["docker", "inspect", "--format", "{{.State.Pid}}", container_id], "inspect", timeout=30)
                self.sandbox_pid = int(pid.strip())
                self.initial_sandbox_denials = pid_denials(self.sandbox_pid)
            # The image workspace is private to this container. Copy once and
            # require a successful transfer before running the generated script.
            await self._exec_docker_command(
                ["docker", "cp", str(workspace) + "/.", container_id + ":/workspace"], "copy", timeout=300)
            return True

        async def stop_container(self, workspace):
            container_id = self.get_container_id(workspace)
            if container_id:
                # On older kernels, denials at a shared ancestor are recorded
                # on the container leaf. Its counters vanish after removal.
                if self.sandbox_pid:
                    self.sandbox_denials = {
                        path: count - self.initial_sandbox_denials[path]
                        for path, count in pid_denials(self.sandbox_pid).items()
                        if path in self.initial_sandbox_denials and count > self.initial_sandbox_denials[path]
                    }
                remove = ["docker", "rm", "-f"]
                if os.environ.get("V2W_CONTAINER_ENGINE") == "podman":
                    remove.extend(["--ignore", "--time", "0"])
                await self._exec_docker_command([*remove, container_id], "remove", timeout=120)
                del self._containers[str(workspace)]
            return True

    class CheckedEngine(EvaluationEngine):
        async def evaluate_single_project(self, result_project, dataset_project):
            self.sandbox_manager.sandbox_pid = None
            self.sandbox_manager.sandbox_denials = {}
            self.deploy_exit = None
            self.deploy_hint = None
            self.initial_denials = pid_denials()
            return await super().evaluate_single_project(result_project, dataset_project)

        def _save_evaluation_result(self, result):
            current = pid_denials()
            denials = {k: current[k] - v for k, v in self.initial_denials.items() if current.get(k, v) > v}
            sandbox_denials = self.sandbox_manager.sandbox_denials
            denials.update(sandbox_denials)
            result["host"] = socket.gethostname()
            if self.deploy_exit is not None:
                result["deploy_exit_code"] = self.deploy_exit
            if self.deploy_hint:
                result["deploy_hint"] = self.deploy_hint
            if denials:
                result["pid_denials"] = denials
                if sandbox_denials or result["status"] != "success":
                    result["stage_error"] = result.get("error")
                    result.update(status="error", error="Host cgroup task limit reached during evaluation")
            super()._save_evaluation_result(result)

        async def _wait_for_port(self, container_id, **kwargs):
            ready = await super()._wait_for_port(container_id, **kwargs)
            if not ready:
                # A missing container, curl or staged launch script is an evaluator fault.
                p = await asyncio.create_subprocess_exec(
                    "docker", "exec", container_id, "sh", "-c", "command -v curl && test -f /workspace/start.sh",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                if await p.wait():
                    raise RuntimeError("Deployment check could not execute in the sandbox")
                _, exit_code, _ = await self.sandbox_manager._exec_docker_command(
                    ["docker", "exec", container_id, "sh", "-c", "cat /tmp/v2w-deploy.exit 2>/dev/null || true"],
                    "read deployment exit status", timeout=20)
                if exit_code.strip().isascii() and exit_code.strip().isdigit() and len(exit_code.strip()) <= 3:
                    self.deploy_exit = int(exit_code.strip())
                _, output, _ = await self.sandbox_manager._exec_docker_command(
                    ["docker", "exec", container_id, "tail", "-c", "8192", "/tmp/deploy.log"],
                    "read deployment log", timeout=20)
                self.deploy_hint = failure_hint(output)
                if self.deploy_hint in ("task_limit", "storage_full", "out_of_memory", "dependency_network"):
                    raise RuntimeError(f"Sandbox deployment failed ({self.deploy_hint})")
            return ready

    class RecordedFunctionalTester(FunctionalTester):
        async def run_workflow(self, **kwargs):
            index = str(kwargs["workflow_idx"])
            self.current_workflow = index
            self.log_dir = kwargs["output_dir"] / "_functional_logs"
            try:
                result = await super().run_workflow(**kwargs)
                for case in result["results"]:
                    if (isinstance(case, dict) and case.get("result") == "Blocked"
                            and failure_hint(str(case.get("reasoning", ""))) == "task_limit"):
                        self.errors.setdefault(index, "functional_task_limit")
                        break
                return result
            except Exception as exc:
                error = self.errors.setdefault(index, "functional_execution_error")
                atomic_json(self.log_dir / f"workflow_{index}.json", {
                    "error": error, "exception": type(exc).__name__,
                    "errno": errno.errorcode.get(exc.errno) if isinstance(exc, OSError) else None,
                    "hint": failure_hint(str(exc))})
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
                *evaluation_command("claude", "--print", "--model", self.model, "--dangerously-skip-permissions",
                                    "--output-format", "json", "-p", prompt), env={**os.environ, **{k: str(v) for k, v in values.items()}},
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
                atomic_json(self.log_dir / f"workflow_{self.current_workflow}.json", {"exit_code": 124, "error": "functional_timeout"})
                return 124
            error = functional_error(proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace"))
            diagnostic = {"exit_code": proc.returncode, "error": error}
            if error:
                diagnostic["hint"] = failure_hint((stdout + stderr).decode(errors="replace"))
                self.errors[self.current_workflow] = error
            atomic_json(self.log_dir / f"workflow_{self.current_workflow}.json", diagnostic)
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
