"""Native upstream Actor with durable workspace and Claude Code trace mounts."""
import argparse
import asyncio
import json
import os
import shlex
import signal
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
from vision2web.core.config import Config
from vision2web.core.logger import setup_logger
from vision2web.core.sandbox import SandboxManager
from vision2web.inference.engine import InferenceEngine
from h_dependencies import TIMEOUT_SECONDS
from common import load_settings, frontend_projects


class DurableSandbox(SandboxManager):
    dependency_error = None
    dependency_seconds = 0.0

    async def start_container(self, workspace):
        if not await super().start_container(workspace):
            raise RuntimeError(f'Sandbox failed to start for {workspace.name}')
        source = (HERE / 'h_dependencies.py').read_text(encoding='utf-8')
        # The command gets SIGTERM before the hard limit and SIGKILL at it.
        command = f'timeout --kill-after=2s {TIMEOUT_SECONDS - 2}s python -u -c {shlex.quote(source)}'
        started = time.monotonic()
        code, stdout, stderr = await self.exec_command(workspace, command)
        self.dependency_seconds = round(time.monotonic() - started, 3)
        log = Path(os.environ['V2W_STREAM_LOG_DIR']) / 'dependency-preflight.log'
        log.write_text(f'{stdout}{stderr}\nExit code: {code}\nElapsed: {self.dependency_seconds}s\n')
        if code != 0:
            reason = f'exceeded {TIMEOUT_SECONDS}s limit' if code in (124, 137) else f'exited {code}'
            error_lines = [line for line in stderr.splitlines() if line.startswith('ERROR:')]
            detail = ' '.join(error_lines) or (stderr or stdout).strip().split('\n')[-1]
            self.dependency_error = f'H dependency preflight {reason}: {detail} (log: {log})'
            raise RuntimeError(self.dependency_error)
        self.logger.info('H dependency preflight completed in %.3fs: %s',
                         self.dependency_seconds, log)
        return True

    async def copy_to_container(self, workspace, container_id=None):
        return Path(os.environ['V2W_BIND_WORKSPACE']).resolve() == workspace.resolve()

    async def copy_from_container(self, workspace, container_id=None, container_path=None, host_path=None):
        return Path(os.environ['V2W_BIND_WORKSPACE']).resolve() == workspace.resolve()


async def run(args):
    cfg = Config()
    cfg.datasets_dir = Path(os.environ['V2W_DATASETS_DIR'])
    cfg.results_dir = Path(args.results)
    cfg.sandbox.image = os.environ['V2W_SANDBOX_IMAGE']
    cfg.inference.framework = 'claude_code'
    actor = load_settings()['config']
    cfg.inference.model = actor['model']
    cfg.inference.api_key = Path(os.environ['V2W_API_KEY_FILE']).read_text().strip()
    cfg.inference.base_url = f'http://{os.environ["V2W_ACTOR_HOST"]}:{args.port}'
    cfg.inference.timeout = args.timeout
    cfg.inference.max_workers = 1
    cfg.inference.max_retries = 0
    setup_logger('vision2web', level='INFO')
    engine = InferenceEngine(cfg)
    sandbox = DurableSandbox(image_name=cfg.sandbox.image, logger=engine.logger)
    engine.adapter.claude_options = {key: actor[key] for key in ('context_window', 'reasoning_effort', 'max_output_tokens')}
    engine.sandbox_manager = sandbox
    engine.adapter.sandbox_manager = sandbox
    project, = frontend_projects(cfg.datasets_dir, [args.project])
    expected = engine._get_project_workspace(project)
    if Path(os.environ['V2W_BIND_WORKSPACE']).resolve() != expected.resolve():
        raise ValueError('Bind workspace differs from the upstream result workspace')
    if (expected / 'start.sh').exists():
        raise ValueError('Previous start.sh found; resume through the supervisor to archive the previous attempt')
    current = asyncio.current_task()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, current.cancel)
    try:
        result = await engine.run_single_project(project)
        if result.get('status') == 'failed' and result.get('error') != 'Agent completed but start.sh was not generated':
            result['status'] = 'infra_error'
        if result.get('status') == 'success' and not (expected / 'start.sh').is_file():
            result = {**result, 'status': 'error', 'error': 'Missing persisted start.sh'}
    except asyncio.CancelledError:
        result = {'project': args.project, 'task_type': 'frontend',
                  'status': 'interrupted', 'error': 'Allocation deadline or supervisor stop'}
    except Exception as exc:
        result = {'project': args.project, 'task_type': 'frontend', 'status': 'error', 'error': str(exc)}
    receipt = Path(args.receipt)
    if sandbox.dependency_error:
        result.update(status='dependency_error', error=sandbox.dependency_error)
    seconds_file = receipt.parent / 'actor-seconds.txt'
    if seconds_file.is_file():
        result['actor_seconds'] = float(seconds_file.read_text())
    result['dependency_seconds'] = sandbox.dependency_seconds
    result['worker_finished_timestamp'] = time.time()
    temporary = receipt.with_suffix('.tmp')
    temporary.write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
    temporary.replace(receipt)
    return 0 if result.get('status') == 'success' else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True)
    parser.add_argument('--results', required=True)
    parser.add_argument('--port', required=True, type=int)
    parser.add_argument('--timeout', required=True, type=int)
    parser.add_argument('--receipt', required=True)
    raise SystemExit(asyncio.run(run(parser.parse_args())))
