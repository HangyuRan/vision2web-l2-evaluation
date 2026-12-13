"""Portable native Vision2Web L2 supervisor; Slurm allocations share durable per-project state."""
import argparse
import concurrent.futures
import fcntl
import hashlib
import json
import os
import platform
import re
import signal
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / 'level2'))
sys.path.insert(0, str(ROOT))
from runner import Backend as HistoricalBackend, request, run_checked
from scheduler import Scheduler, atomic_json
from h_dependencies import TIMEOUT_SECONDS
from actor_report import collect, check_finished
from common import frontend_projects, read_task_names



def scheduler_config(config):
    cfg = dict(config)
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', cfg['model']):
        raise ValueError('Use a filesystem-safe model serving alias in config.model')
    positive = ('gpu_count', 'tensor_parallel_size', 'workers_per_replica',
                'task_timeout_seconds', 'wall_seconds', 'shutdown_reserve_seconds',
                'startup_timeout_seconds', 'worker_cleanup_seconds',
                'worker_setup_allowance_seconds', 'max_model_len', 'max_num_seqs', 'base_port')
    for field in positive:
        if type(cfg.get(field)) is not int or cfg[field] <= 0:
            raise ValueError(f'{field} must be a positive integer')
    for field in ('max_server_restarts', 'max_infrastructure_retries', 'seed'):
        if type(cfg.get(field)) is not int or cfg[field] < 0:
            raise ValueError(f'{field} must be a nonnegative integer')
    if cfg['gpu_count'] % cfg['tensor_parallel_size']:
        raise ValueError('gpu_count must be divisible by tensor_parallel_size')
    if cfg['wall_seconds'] <= cfg['shutdown_reserve_seconds']:
        raise ValueError('wall_seconds must exceed shutdown_reserve_seconds')
    memory = cfg.get('gpu_memory_utilization')
    if isinstance(memory, bool) or not isinstance(memory, (int, float)) or not 0 < memory < 1:
        raise ValueError('gpu_memory_utilization must be between zero and one')
    cfg['physical_gpu_count'] = cfg['gpu_count']
    cfg['gpu_count'] //= cfg['tensor_parallel_size']
    cfg['workers_per_gpu'] = cfg['workers_per_replica']
    cfg['worker_setup_allowance_seconds'] += TIMEOUT_SECONDS
    if cfg['base_port'] + cfg['gpu_count'] - 1 > 65535:
        raise ValueError('Replica ports exceed 65535')
    return cfg


def device_groups(count, tp, visible=None):
    devices = visible.split(',') if visible else [str(i) for i in range(count)]
    if len(devices) != count or any(not d or d != d.strip() for d in devices):
        raise ValueError(f'Expected {count} CUDA_VISIBLE_DEVICES entries; got {devices}')
    if len(set(devices)) != len(devices) or count % tp:
        raise ValueError('GPU device entries must be unique and evenly divisible by TP')
    return [','.join(devices[i:i + tp]) for i in range(0, count, tp)]


def container_env(settings):
    env = dict(os.environ)
    # Persistent binds and name suffixes are task-specific, never inherited by probes.
    for name in ('V2W_BIND_WORKSPACE', 'V2W_BIND_TRACE', 'V2W_CONTAINER_SUFFIX',
                 'V2W_REASONING_EFFORT', 'V2W_STREAM_LOG_DIR'):
        env.pop(name, None)
    env.update(V2W_CONTAINER_ENGINE=settings['engine'], V2W_SANDBOX_IMAGE=settings['image'],
               V2W_ACTOR_HOST=settings['actor_host'], V2W_API_KEY_FILE=str(settings['key_file']))
    if settings.get('container_bin'):
        env['V2W_CONTAINER_BIN'] = settings['container_bin']
    env['PATH'] = f'{HERE / "bin"}:' + env.get('PATH', '')
    return env


def inspect_image(settings, env, metadata=False):
    docker = str(HERE / 'bin/docker')
    def inspect():
        return subprocess.run([docker, 'image', 'inspect', settings['image']],
                              env=env, text=True, capture_output=True, timeout=60)
    result = inspect()
    if result.returncode:
        archive = os.environ.get('V2W_IMAGE_ARCHIVE', os.environ.get('V2W_SANDBOX_ARCHIVE', ''))
        if not archive or not Path(archive).is_file():
            raise RuntimeError('Sandbox image unavailable on this node; set V2W_IMAGE_ARCHIVE to its shared archive')
        subprocess.run([docker, 'load', '-i', archive], env=env, check=True, timeout=1200,
                       stdout=subprocess.DEVNULL)
        result = inspect()
    if result.returncode:
        raise RuntimeError('Cannot inspect the configured sandbox image after loading archive')
    record = json.loads(result.stdout)[0]
    expected = {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(platform.machine(), platform.machine())
    if record.get('Architecture') != expected:
        raise RuntimeError(f'Sandbox architecture {record.get("Architecture")} does not match {expected}; '
                           'rebuild the image on a node with the target CPU architecture')
    return record if metadata else record['Id']


def preflight(settings, config):
    from vision2web.inference.prompts import FRONTEND_PROMPT
    if os.environ.get('SLURM_NTASKS', '1') != '1':
        raise ValueError('Submit one Slurm task owning all GPUs, not multiple copies of this supervisor')
    for path in (settings['root'], settings['datasets'], settings['model_dir'], settings['output']):
        if any(char in str(path) for char in ('\n', '\r', ':')):
            raise ValueError('Paths containing newline or colon are unsupported')
    names = read_task_names(settings['task_list'])
    projects = frontend_projects(settings['datasets'], names)
    key = settings['key_file'].read_text().strip()
    if not key:
        raise ValueError('Local Actor API key file is empty')
    groups = device_groups(config['physical_gpu_count'], config['tensor_parallel_size'],
                           os.environ.get('CUDA_VISIBLE_DEVICES'))
    for port in range(config['base_port'], config['base_port'] + config['gpu_count']):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', port))
    env = container_env(settings)
    image_record = inspect_image(settings, env, metadata=True)
    settings['sandbox_image_record'] = image_record
    hardware = {'devices': groups}
    experiment = {
        'profile': 'vision2web', 'model': config['model'], 'framework': 'claude_code',
        'task': 'frontend', 'projects': names, 'effort': config['reasoning_effort'],
        'qwen_effort': config['reasoning_effort_map'].get(config['reasoning_effort'], config['reasoning_effort']),
        'max_tokens_per_response': config['max_output_tokens'], 'context_window': config['context_window'], 'model_retries': 0,
        'config': config, 'task_timeout_seconds': config['task_timeout_seconds'],
        'workers_per_gpu': config['workers_per_gpu'], 'gpu_count': config['gpu_count'],
        'sandbox_image': settings['image'], 'sandbox_image_id': image_record['Id'],
        'container_engine': settings['engine'], 'model_dir': str(settings['model_dir']),
        'h': os.environ.get('V2W_H0_DIR') or None,
        'datasets': str(settings['datasets']),
        'frontend_prompt_sha256': hashlib.sha256(FRONTEND_PROMPT.encode()).hexdigest(),
    }
    return projects, groups, key, hardware, experiment, env


class Backend(HistoricalBackend):
    def __init__(self, settings, config, groups, key, env, session, run_lock_fd):
        self.settings, self.config, self.devices = settings, config, groups
        self.run_lock_fd = run_lock_fd
        self.output, self.key, self.env, self.session = settings['output'], key, env, session
        self.logs = self.output / '_control' / session
        self.logs.mkdir(parents=True)
        self.servers = {}
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=config['gpu_count'])
        self.docker = str(HERE / 'bin/docker')
        self.smoke_passed = False

    def probe(self, gpu):
        reply = request(self.config['base_port'] + gpu, self.key, '/v1/models', timeout=15)
        model = self.config['model']
        if not any(m['id'] == model for m in reply['data']):
            raise RuntimeError(f'Replica {gpu} did not expose {model}')
        return True

    def poll_servers(self, now, restart, active_gpus):
        if restart:
            for gpu, server in self.servers.items():
                retry = self.output / '_control' / f'retry-server-{gpu}'
                if (server['dead'] and server['proc'].poll() is not None
                        and gpu not in active_gpus and retry.exists()):
                    self.start_server(gpu, server['restarts'] + 1)
                    retry.unlink()
        return super().poll_servers(now, restart, active_gpus)

    def start_server(self, gpu, restarts=0):
        # The installed FlashInfer cubin wheel is shared read-only. Compiled
        # kernels and all process-specific caches belong to this node and GPU.
        cache = Path(self.env['V2W_NODE_TMP']) / f'replica-{gpu}'
        cache.mkdir(exist_ok=True)
        env = dict(self.env, CUDA_VISIBLE_DEVICES=self.devices[gpu],
                   V2W_MODEL_DIR=str(self.settings['model_dir']),
                   V2W_VLLM_PYTHON=str(self.settings['vllm_python']),
                   V2W_MODEL_PORT=str(self.config['base_port'] + gpu),
                   V2W_TENSOR_PARALLEL_SIZE=str(self.config['tensor_parallel_size']),
                   V2W_MAX_MODEL_LEN=str(self.config['max_model_len']),
                   V2W_MAX_NUM_SEQS=str(self.config['max_num_seqs']),
                   V2W_GPU_MEMORY_UTILIZATION=str(self.config['gpu_memory_utilization']),
                   VLLM_CACHE_ROOT=str(cache / 'vllm'), VLLM_CONFIG_ROOT=str(cache / 'config'),
                   FLASHINFER_WORKSPACE_BASE=str(cache / 'flashinfer'), FLASHINFER_NO_DOWNLOAD='1',
                   XDG_CACHE_HOME=str(cache), HF_HOME=str(cache / 'huggingface'),
                   TORCHINDUCTOR_CACHE_DIR=str(cache / 'inductor'), TORCH_EXTENSIONS_DIR=str(cache / 'extensions'),
                   TRITON_HOME=str(cache), TRITON_CACHE_DIR=str(cache / 'triton'), CUDA_CACHE_PATH=str(cache / 'cuda'),
                   HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', OMP_NUM_THREADS='1',
                   RAYON_NUM_THREADS='4', TOKENIZERS_PARALLELISM='false',
                   MAX_JOBS='8', TORCHINDUCTOR_COMPILE_THREADS='4',
                   CC=os.getenv('CC') or shutil.which('gcc-13') or 'gcc',
                   CXX=os.getenv('CXX') or shutil.which('g++-13') or 'g++')
        options = {'model': 'ACTOR_MODEL', 'dtype': 'DTYPE',
                   'max_num_batched_tokens': 'MAX_NUM_BATCHED_TOKENS', 'reasoning_parser': 'REASONING_PARSER',
                   'tool_call_parser': 'TOOL_CALL_PARSER', 'reasoning_effort_map': 'REASONING_EFFORT_MAP',
                   'limit_mm_per_prompt': 'LIMIT_MM_PER_PROMPT', 'seed': 'SEED'}
        for field, name in options.items():
            value = self.config[field]
            env['V2W_' + name] = json.dumps(value) if isinstance(value, dict) else str(value)
        with (self.logs / f'vllm-replica{gpu}-restart{restarts}.log').open('w') as log:
            proc = subprocess.Popen(['bash', str(HERE / 'serve.sh')], env=env, cwd=cache,
                                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        self.servers[gpu] = {'proc': proc, 'started': time.monotonic(), 'ready': False,
                             'future': None, 'last_check': 0, 'failures': 0,
                             'restarts': restarts, 'dead': False}
        print(f'Starting replica {gpu}: devices={self.devices[gpu]}, '
              f'port={self.config["base_port"] + gpu}', flush=True)

    def container_smoke(self, port):
        cid = run_checked([self.docker, 'create', '--name', f'v2w-smoke-{self.session}',
                           self.settings['image'], 'sleep', 'infinity'], env=self.env).strip()
        try:
            subprocess.run([self.docker, 'start', cid], env=self.env, check=True,
                           stdout=subprocess.DEVNULL, timeout=30)
            code = """import json,sys,urllib.request
from playwright.sync_api import sync_playwright
p=json.load(sys.stdin)
r=urllib.request.Request(p['url'],headers={'Authorization':'Bearer '+p['key']})
with urllib.request.urlopen(r,timeout=20) as f: assert json.load(f)['data']
with sync_playwright() as x:
 b=x.chromium.launch(headless=True,executable_path='/usr/bin/chromium',args=['--no-sandbox'])
 page=b.new_page(); page.set_content('<h1>READY</h1>')
 assert page.locator('h1').inner_text()=='READY' and len(page.screenshot())>100
 b.close()
print('container_api_and_browser_passed')"""
            result = subprocess.run([self.docker, 'exec', '-i', cid, 'python3', '-c', code],
                                    input=json.dumps({'url': f'http://{self.settings["actor_host"]}:{port}/v1/models',
                                                      'key': self.key}), text=True, capture_output=True,
                                    env=self.env, timeout=90)
            if result.returncode:
                raise RuntimeError('Container API/browser probe failed: ' + result.stderr[-1200:])
            atomic_json(self.logs / 'container-probe.json', {'status': 'passed'})
            self.smoke_passed = True
        finally:
            subprocess.run([self.docker, 'rm', '-f', cid], env=self.env, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def start_worker(self, name, gpu, workspace, trace, receipt, directory, timeout):
        suffix = f'{self.session}-g{gpu}'
        (directory / 'tmp').mkdir(mode=0o1777)
        env = dict(self.env, V2W_BIND_WORKSPACE=str(workspace), V2W_BIND_TRACE=str(trace),
                   V2W_CONTAINER_SUFFIX=suffix, V2W_DATASETS_DIR=str(self.settings['datasets']),
                   V2W_STREAM_LOG_DIR=str(directory))
        command = [str(self.settings['python']), '-u', str(HERE / 'worker.py'),
                   '--project', name, '--results', str(self.output),
                   '--port', str(self.config['base_port'] + gpu),
                   '--timeout', str(timeout), '--receipt', str(receipt)]
        with (directory / 'worker.log').open('w') as log:
            # Keep replacement supervisors out while a worker survives its parent.
            proc = subprocess.Popen(command, env=env, cwd=ROOT, stdout=log,
                                    stderr=subprocess.STDOUT, start_new_session=True,
                                    pass_fds=(self.run_lock_fd,))
        return {'proc': proc, 'container': f'frontend_{name}_claude_code_{self.config["model"]}-{suffix}'}


def write_report(output, model):
    tasks = collect(output, model)
    check_finished(tasks)
    atomic_json(output / 'report.json', tasks)


def main():
    from common import load_settings
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, help='Defaults to V2W_CONFIG or adjacent config.json')
    args = parser.parse_args()
    supervisor_started = time.time()
    scheduler = None
    pending_stop = None

    def on_signal(signum, frame):
        nonlocal pending_stop
        if pending_stop is None:
            pending_stop = 'allocation_deadline' if signum == signal.SIGUSR1 else 'signal'
        if scheduler is not None:
            scheduler.request_stop(pending_stop)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGUSR1):
        signal.signal(sig, on_signal)
    settings = load_settings(args.config)
    config = scheduler_config(settings['config'])
    output = settings['output']
    control = output / '_control'
    control.mkdir(parents=True, exist_ok=True)
    with (control / 'run.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        projects, groups, key, hardware, experiment, env = preflight(settings, config)
        session = f'j{os.environ.get("SLURM_JOB_ID", "local")}-{time.time_ns()}'
        atomic_json(control / f'{session}-preflight.json', {'hardware': hardware, 'experiment': experiment})
        # The wall clock began before image import/preflight. Convert once to
        # monotonic time so local clock corrections cannot extend this allocation.
        now = time.time()
        start = float(os.environ.get('V2W_ALLOCATION_STARTED_AT', supervisor_started))
        end = min(start + config['wall_seconds'], float(os.environ.get('SLURM_JOB_END_TIME') or 'inf'))
        deadline = time.monotonic() + end - config['shutdown_reserve_seconds'] - now
        scratch_base = settings['scratch']
        scratch_base.mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(prefix=f'v2w-{session}-', dir=scratch_base))
        env.update(V2W_NODE_TMP=str(scratch))
        backend = Backend(settings, config, groups, key, env, session, run_lock_fd=lock.fileno())
        try:
            scheduler = Scheduler(backend, output, [p.name for p in projects], experiment, config, deadline)
            if pending_stop:
                scheduler.request_stop(pending_stop)
            if scheduler.persist()['all_finished']:
                write_report(output, config['model'])
                print('All tasks are complete; retained the saved results.')
                return 0
            if not any(scheduler.pending()):
                scheduler.request_stop('infrastructure_failure')
                return 2
            for gpu in range(config['gpu_count']):
                if scheduler.stop_reason:
                    break
                backend.start_server(gpu)
            print(f'{len(projects)} tasks, {len(groups)} replicas, '
                  f'{config["workers_per_replica"]} actors/replica, '
                  f'{config["task_timeout_seconds"]} seconds/task. Results: {output}', flush=True)
            result = scheduler.run()
            if result == 0:
                write_report(output, config['model'])
            return result
        finally:
            backend.close()
            if scheduler is not None:
                scheduler.persist()
            print(f'Results and traces preserved at {output}. Evaluation is a separate CPU step.', flush=True)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f'FATAL: {exc}', file=sys.stderr, flush=True)
        raise SystemExit(2)
