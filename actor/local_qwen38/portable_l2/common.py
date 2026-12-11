"""Portable, credential-free configuration for the native Level-2 baseline."""
import json
import os
import re
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = HERE.parents[1]

def _path(name, default, root):
    value = Path(os.environ.get(name, str(default))).expanduser()
    return (value if value.is_absolute() else root / value).resolve()

def _executable(name, default, root):
    # Python venv identity comes from the invoked path. resolve() follows its
    # symlink to the base interpreter and silently discards the venv packages.
    value = Path(os.environ.get(name, str(default))).expanduser()
    return os.path.abspath(value if value.is_absolute() else root / value)

def read_task_names(path):
    names = [line.strip() for line in Path(path).read_text().splitlines()
             if line.strip() and not line.lstrip().startswith('#')]
    if not names or len(set(names)) != len(names):
        raise ValueError('Task list must be nonempty, with no duplicates')
    if any(not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name) for name in names):
        raise ValueError('Invalid task name in task list')
    return names

def frontend_projects(datasets, names):
    """Select native L2 projects and validate the inputs the engine will copy."""
    from vision2web.core.dataset import DatasetManager

    dataset = {p.name: p for p in DatasetManager(datasets).discover_projects('frontend')}
    selected = []
    for name in names:
        project = dataset.get(name)
        if project is None:
            raise ValueError(f'Missing frontend project: {name}')
        if not project.prompt_path or not project.prompt_path.is_file():
            raise ValueError(f'{name}: missing prompt.txt')
        if not any(p.is_file() for p in project.prototypes_dir.iterdir()):
            raise ValueError(f'{name}: no prototype images')
        inputs = [project.prototypes_dir, project.prompt_path]
        if project.resources_dir:
            inputs.append(project.resources_dir)
        # copytree follows links. An input link could expose the hidden workflow.
        for source in inputs:
            if source.is_symlink() or (source.is_dir() and any(
                    path.is_symlink() or path.name == 'workflow.json' for path in source.rglob('*'))):
                raise ValueError(f'{name}: unsafe file or link in Actor inputs: {source}')
        selected.append(project)
    return selected


def load_settings(config_path=None):
    root = Path(os.environ.get('V2W_ROOT', str(DEFAULT_ROOT))).expanduser().resolve()
    config_file = Path(config_path or os.environ.get('V2W_CONFIG', str(HERE / 'config.json'))).expanduser().resolve()
    config = json.loads(config_file.read_text())
    positive = ('gpu_count', 'tensor_parallel_size', 'workers_per_replica',
                'task_timeout_seconds', 'wall_seconds', 'shutdown_reserve_seconds',
                'startup_timeout_seconds', 'worker_cleanup_seconds',
                'worker_setup_allowance_seconds', 'max_model_len', 'max_num_seqs')
    for name in positive:
        if type(config.get(name)) is not int or config[name] <= 0:
            raise ValueError(f'{name} must be a positive integer')
    for name in ('max_server_restarts', 'max_infrastructure_retries', 'seed'):
        if type(config.get(name)) is not int or config[name] < 0:
            raise ValueError(f'{name} must be a nonnegative integer')
    if config['gpu_count'] % config['tensor_parallel_size']:
        raise ValueError('gpu_count must be divisible by tensor_parallel_size')
    replicas = config['gpu_count'] // config['tensor_parallel_size']
    if type(config.get('base_port')) is not int or not 1024 <= config['base_port'] <= 65535 - replicas + 1:
        raise ValueError('Invalid base_port or replica port range')
    memory = config.get('gpu_memory_utilization')
    if type(memory) not in (int, float) or not 0 < memory < 1:
        raise ValueError('gpu_memory_utilization must be between 0 and 1')
    if config['shutdown_reserve_seconds'] >= config['wall_seconds']:
        raise ValueError('Shutdown reserve must be shorter than the allocation')
    if config['max_num_seqs'] < config['workers_per_replica']:
        raise ValueError('max_num_seqs must cover workers_per_replica')
    engine = os.environ.get('V2W_CONTAINER_ENGINE', 'podman')
    if engine not in ('docker', 'podman'):
        raise ValueError('V2W_CONTAINER_ENGINE must be docker or podman')
    return {
        'root': root, 'config': config, 'config_file': config_file,
        'datasets': _path('V2W_DATASETS_DIR', root / 'datasets', root),
        'model_dir': _path('V2W_MODEL_DIR', root / 'models/Qwen3.8-27B', root),
        'output': _path('V2W_OUTPUT', root / 'results/actor', root),
        'key_file': _path('V2W_API_KEY_FILE', root / '.cache/local_api_key', root),
        'python': _executable('V2W_PYTHON', root / '.venv/bin/python', root),
        'vllm_python': _executable('V2W_VLLM_PYTHON', root / '.venv-vllm/bin/python', root),
        'image': os.environ.get('V2W_SANDBOX_IMAGE', 'localhost/vision2web-sandbox:arm64'),
        'engine': engine,
        'container_bin': os.environ.get('V2W_CONTAINER_BIN', shutil.which(engine) or engine),
        'actor_host': os.environ.get('V2W_ACTOR_HOST', 'host.docker.internal' if engine == 'docker' else '10.0.2.2'),
        'task_list': _path('V2W_TASK_LIST', root / 'tasks.txt', root),
        'scratch': _path('V2W_SCRATCH', os.environ.get('SLURM_TMPDIR', os.environ.get('TMPDIR', '/tmp')), root),
    }
