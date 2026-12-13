"""Read-only asset checks and a CPU probe using the production frontend Actor."""
import asyncio
from collections import defaultdict
from graphlib import TopologicalSorter
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid

ROOT = Path(__file__).resolve().parent
ACTOR = ROOT / 'actor'
PORTABLE = ACTOR / 'local_qwen38/portable_l2'
sys.path[:0] = [str(PORTABLE), str(ACTOR)]


def required_file(path):
    if not path.is_file() or not os.access(path, os.R_OK) or not path.stat().st_size:
        raise ValueError(f'Missing, unreadable or empty file: {path}')
    return path


def validate_frontend(datasets, tasks):
    from common import frontend_projects
    projects = frontend_projects(datasets, tasks)
    count = 0
    missing = {}
    for project in projects:
        if not required_file(project.prompt_path).read_text().strip():
            raise ValueError(f'Empty frontend prompt: {project.prompt_path}')
        prototypes = sorted(project.prototypes_dir.glob('*'))
        names = set()
        for image in prototypes:
            if image.suffix.lower() not in {'.jpg', '.jpeg', '.png'}:
                continue
            with required_file(image).open('rb') as stream:
                head = stream.read(8)
            if not (head.startswith(b'\xff\xd8\xff') or head == b'\x89PNG\r\n\x1a\n'):
                raise ValueError(f'Invalid prototype image: {image}')
            names.add(image.stem)
            count += 1
        if not names:
            raise ValueError(f'No prototype images: {project.prototypes_dir}')
        workflow = json.loads(required_file(project.workflow_path).read_text())
        if not isinstance(workflow, list) or not workflow or any(
                not isinstance(w, dict) or not isinstance(w.get('prototype'), dict) for w in workflow):
            raise ValueError(f'Invalid frontend workflow: {project.workflow_path}')
        unmatched = sorted({k for w in workflow for k in w['prototype']} - names)
        if unmatched:
            missing[project.name] = unmatched
    return {'task_count': len(projects), 'prototype_count': count,
            'unmatched_workflow_prototypes': missing}


def check_shards(model, weight_map):
    expected = defaultdict(set)
    for tensor, name in weight_map.items():
        if not isinstance(name, str) or not re.fullmatch(r'model-\d+-of-\d+\.safetensors', name):
            raise ValueError(f'Invalid model shard name: {name!r}')
        expected[name].add(tensor)
    if not expected:
        raise ValueError('Empty model weight map')
    declared = {f'model-{i:05d}-of-{len(expected):05d}.safetensors' for i in range(1, len(expected) + 1)}
    if expected.keys() != declared:
        raise ValueError('Incomplete or inconsistent numbered model shard set in index')
    for name, tensors in expected.items():
        path = required_file(model / name)
        with path.open('rb') as stream:
            size = int.from_bytes(stream.read(8), 'little')
            if not 0 < size <= min(100_000_000, path.stat().st_size - 8):
                raise ValueError(f'Invalid safetensors header size: {path}')
            header = json.loads(stream.read(size))
        header.pop('__metadata__', None)
        if header.keys() != tensors:
            raise ValueError(f'Index and shard tensor names differ: {path}')
        payload = max(value['data_offsets'][1] for value in header.values())
        if path.stat().st_size != 8 + size + payload:
            raise ValueError(f'Invalid model shard size (truncated or mismatched): {path}')
    return len(expected)


def check_archive(path, image):
    with tarfile.open(required_file(path)) as archive:
        manifest = json.load(archive.extractfile('manifest.json'))
        for entry in manifest:
            if image in entry.get('RepoTags', []):
                members = [entry['Config'], *entry['Layers']]
                if not entry['Layers'] or any(archive.getmember(m).size == 0 for m in members):
                    raise ValueError(f'Missing image config or layers: {path}')
                return len(entry['Layers'])
    raise ValueError(f'Image {image} is absent from {path}')


def contained(path, root):
    try:
        result = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f'{path} is missing or has an invalid link') from exc
    if not result.is_relative_to(root.resolve()):
        raise ValueError(f'{path} must resolve inside {root}')
    return result


def check_script(path):
    required_file(path)
    with path.open('rb') as stream:
        shebang = stream.readline(256)
    if path.suffix in ('.py', '.pyw') or (shebang.startswith(b'#!') and b'python' in shebang):
        try:
            compile(path.read_bytes(), str(path), 'exec')
        except SyntaxError as error:
            raise ValueError(f'Invalid Python script {path}: {error}') from error
    elif path.suffix in ('.sh', '.bash') or (shebang.startswith(b'#!') and b'sh' in shebang):
        subprocess.run(['bash', '-n', str(path)], check=True)


# From harness-rsi-v2/harness/validate.py. Resolve hook commands in the same
# namespaces they will occupy inside the Actor container.
_INTERPRETER = re.compile(r'(?:/(?:usr/(?:local/)?)?bin/)?'
                          r'(python(?:[23](?:\.\d+)?)?|sh|bash|dash|zsh|ksh|node(?:js)?|ruby|perl|php|lua|Rscript)')
_SCRIPT_SUFFIXES = {'.py', '.pyw', '.sh', '.bash', '.zsh', '.ksh', '.js', '.cjs', '.mjs',
                    '.ts', '.cts', '.mts', '.rb', '.pl', '.php', '.lua', '.r', '.awk'}


def hook_program(command, h):
    if not isinstance(command, str) or re.search(r'[\x00\r\n`$;&|<>()*?\[\]{}!#~\\]', command):
        raise ValueError('command must be a literal invocation of a mounted script')
    args = shlex.split(command)
    interpreter = _INTERPRETER.fullmatch(args[0]) if args else None
    if interpreter:
        args.pop(0)
        name = interpreter[1]
        while args and ((name.startswith('python') and re.fullmatch('-[uBEOIS]+', args[0]))
                        or (name.endswith('sh') and re.fullmatch('-[eux]+', args[0]))):
            args.pop(0)
        if args[:1] == ['--']:
            args.pop(0)
    if not args:
        raise ValueError('command requires a mounted script')

    def mounted_file(arg):
        for prefix, directory, key in [('/workspace/.claude/hooks/', 'hooks', 'hooks/'),
                                       ('/workspace/.claude/skills/', 'capabilities', '')]:
            if arg.startswith(prefix):
                rel = arg[len(prefix):]
                parts = rel.split('/')
                if any(part in ('', '.', '..') for part in parts) or (not key and len(parts) < 2):
                    raise ValueError(f'invalid mounted script path {arg!r}')
                root = h / directory
                contained(root, h)
                path = root / rel
                if not contained(path, root).is_file():
                    raise ValueError(f'{arg} must name a file')
                return key + rel, (root, path)
        raise ValueError(f'{arg!r} must name a script under /workspace/.claude/hooks/ or /workspace/.claude/skills/')

    program = mounted_file(args[0])
    for arg in args[1:]:
        value = arg.split('=', 1)[-1] if arg.startswith('-') else arg
        if value.startswith('/workspace/.claude/') or Path(value).suffix.lower() in _SCRIPT_SUFFIXES:
            mounted_file(value)
    return program


def validate_h(h):
    """Runs in the existing vLLM Python, which supplies JSON Schema locally."""
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import ValidationError
    from packaging.requirements import Requirement

    def verify(path, schema):
        value = json.loads(required_file(path).read_text())
        try:
            Draft202012Validator(schema).validate(value)
        except ValidationError as error:
            raise ValueError(f'{path}: {error.message}') from error
        return value

    schemas = {name: json.loads((ROOT / 'configs' / f'{name}.schema.json').read_text())
               for name in ('contract', 'hooks')}
    caps = contained(h / 'capabilities', h)
    if not required_file(contained(h / 'orchestrator.md', h)).read_text().strip():
        raise ValueError(f'{h}/orchestrator.md is empty')
    graph = {}
    scripts = set()
    hooks = h / 'hooks'
    for directory in (caps, hooks):
        if directory == hooks and not (hooks.exists() or hooks.is_symlink()):
            continue
        if not contained(directory, h).is_dir():
            raise ValueError(f'Missing H directory: {directory}')
        for path in directory.rglob('*'):
            if path.is_symlink():
                target = contained(path, directory)
                if path.readlink().is_absolute() or path.parent.resolve().is_relative_to(target):
                    raise ValueError(f'Invalid symlink inside H mount: {path}')
            if path.is_file() and (path.suffix.lower() in _SCRIPT_SUFFIXES or path.stat().st_mode & 0o111):
                scripts.add(path)
    for cap in sorted(caps.iterdir()):
        if not cap.is_dir():
            continue
        required_file(cap / 'SKILL.md')
        contract = verify(cap / 'contract.json', schemas['contract'])
        if contract['id'] != cap.name:
            raise ValueError(f'{cap}: contract id differs from directory name')
        graph[cap.name] = contract['dependencies']
        for package in contract['runtime_requirements']['packages']:
            if Requirement(package).url:
                raise ValueError(f'{cap}: invalid package requirement: {package}')
        for interface in contract['interfaces']:
            rel = Path(interface['entrypoint'])
            if rel.is_absolute() or '..' in rel.parts:
                raise ValueError(f'{cap}: invalid entrypoint {rel}')
            scripts.add(required_file(contained(cap / rel, cap)))
    if not graph or any(dep not in graph for deps in graph.values() for dep in deps):
        raise ValueError(f'{h}: missing capability or dependency')
    list(TopologicalSorter(graph).static_order())
    settings = h / 'settings.json'
    if settings.exists() or settings.is_symlink():
        data = verify(contained(settings, h), schemas['hooks'])
        for groups in data['hooks'].values():
            for group in groups:
                for hook in group['hooks']:
                    _, (_, path) = hook_program(hook['command'], h)
                    scripts.add(path)
    for path in sorted(scripts):
        check_script(path)
    return {'capabilities': sorted(graph), 'script_count': len(scripts)}


def validate(env: dict[str, str], tasks: list[str]):
    canonical = (ROOT / 'configs/tasks_66.txt').read_text().splitlines()
    if tasks != canonical or len(set(tasks)) != 66:
        raise ValueError('Expected the 66 canonical frontend tasks in official order')
    data = validate_frontend(Path(env['V2W_DATASETS_DIR']), tasks)
    executables = ['V2W_PYTHON', 'V2W_VLLM_PYTHON', 'V2W_CONTAINER_BIN']
    if 'V2W_LITELLM_PYTHON' in env:
        executables.append('V2W_LITELLM_PYTHON')
    for key in executables:
        path = required_file(Path(env[key]))
        if not os.access(path, os.X_OK):
            raise ValueError(f'{key} is not executable: {path}')
    if env['V2W_CONTAINER_ENGINE'] not in ('podman', 'docker'):
        raise ValueError('Select Podman or Docker as the container engine')
    if not required_file(Path(env['V2W_API_KEY_FILE'])).read_text().strip():
        raise ValueError('Local Actor key file is empty')
    model = Path(env['V2W_MODEL_DIR'])
    for name in ('config.json', 'tokenizer.json', 'tokenizer_config.json', 'preprocessor_config.json'):
        required_file(model / name)
    index = json.loads(required_file(model / 'model.safetensors.index.json').read_text())
    data['model_shards'] = check_shards(model, index['weight_map'])
    data['image_layers'] = check_archive(Path(env['V2W_IMAGE_ARCHIVE']), env['V2W_SANDBOX_IMAGE'])
    data['h'] = None
    if env.get('V2W_H0_DIR'):
        proc = subprocess.run([env['V2W_VLLM_PYTHON'], '-B', __file__, '--check-h', env['V2W_H0_DIR']],
                              text=True, stdout=subprocess.PIPE, check=True)
        data['h'] = json.loads(proc.stdout)
    return data


def digest(path):
    if path.is_file():
        with path.open('rb') as stream:
            hasher = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                hasher.update(block)
            return hasher.hexdigest()
    return None


def tree(path):
    return {p.relative_to(path).as_posix(): digest(p) for p in path.rglob('*') if p.is_file()}


def actor_inputs(path):
    return {'prompt_sha256': digest(path / 'prompt.txt'), 'prototypes': tree(path / 'prototypes'),
            'resources_present': (path / 'resources').is_dir(), 'resources': tree(path / 'resources')}


def clock_paths(path):
    return sorted(item.relative_to(path).as_posix() for item in path.rglob('*')
                  if 'clock' in item.name.lower() or item.name.lower().startswith('runtime-claude'))


def live_inventory():
    import os
    import shutil
    import sys
    from importlib.metadata import version
    import PIL
    import numpy
    root = Path('/workspace')
    settings = Path('/root/.claude/settings.json')
    instructions = Path('/root/.claude/CLAUDE.md')
    orchestrator = root / 'CLAUDE.md'
    skills = root / '.claude/skills'
    hooks = root / '.claude/hooks'
    mountinfo = [line.split() for line in Path('/proc/self/mountinfo').read_text().splitlines()]
    points = {row[4]: row[5].split(',') for row in mountinfo}
    locations = map(str, [orchestrator, skills, hooks, settings, instructions])
    return {
        **actor_inputs(root),
        'claude_tmpdir': os.environ.get('CLAUDE_CODE_TMPDIR'),
        'claude_tmpfs': Path('/claude-tmp').is_dir() and any(
            row[4] == '/claude-tmp' and row[row.index('-') + 1] == 'tmpfs' for row in mountinfo),
        'playwright': version('playwright'),
        'workflow_visible': any(root.rglob('workflow.json')),
        'actor_clock': (root / '.runtime/task_clock.json').exists(),
        'workspace_clock_paths': clock_paths(root),
        'claude_clock_paths': clock_paths(Path('/root/.claude')),
        'tmp_clock_paths': clock_paths(Path('/tmp')),
        'file_history_bind': any(p == '/root/.claude/file-history' or
                                 p.startswith('/root/.claude/file-history/') for p in points),
        'runtime_directory': (root / '.runtime').exists(),
        'runtime_instructions': instructions.exists() or (root / 'runtime-claude.md').exists(),
        'no_custom_h_env': os.environ.get('V2W_NO_CUSTOM_H'),
        'orchestrator_sha256': digest(orchestrator), 'skills_present': skills.is_dir(),
        'skills': tree(skills), 'settings_sha256': digest(settings), 'hooks_present': hooks.is_dir(),
        'hooks': tree(hooks),
        'h_mounts': {p: ('ro' if 'ro' in points[p] else 'rw') for p in locations if p in points},
        'native_playwright_skill': digest(Path('/root/.claude/skills/playwright-cli/SKILL.md')),
        'claude': shutil.which('claude'), 'python': sys.executable,
        'pillow': PIL.__version__, 'numpy': numpy.__version__,
    }


def compare_probe(expected, observed):
    for key, value in expected.items():
        if key not in observed or observed[key] != value:
            raise RuntimeError(f'Actor container differs from expected {key}: {observed.get(key)!r}')


def expected_h(h):
    mounts = {}
    if h:
        mounts = {'/workspace/CLAUDE.md': 'ro', '/workspace/.claude/skills': 'ro'}
        for source, target in [('hooks', '/workspace/.claude/hooks'), ('settings.json', '/root/.claude/settings.json')]:
            if (h / source).exists():
                mounts[target] = 'ro'
    return {
        'h_mounts': mounts, 'no_custom_h_env': None if h else '1',
        'orchestrator_sha256': digest(h / 'orchestrator.md') if h else None,
        'skills_present': bool(h), 'skills': tree(h / 'capabilities') if h else {},
        'settings_sha256': digest(h / 'settings.json') if h else None,
        'hooks_present': bool(h and (h / 'hooks').is_dir()), 'hooks': tree(h / 'hooks') if h else {},
    }


async def run_probe(task, attempt):
    from common import frontend_projects, load_settings
    from inference import container_env, inspect_image
    from worker import Config, DurableSandbox, InferenceEngine

    settings = load_settings()
    env = container_env(settings)
    wrapper = str(PORTABLE / 'bin/docker')
    podman = settings['engine'] == 'podman'
    if podman:
        info = json.loads(subprocess.check_output([wrapper, 'info', '--format', 'json'], env=env))
        if not info['host']['security']['rootless'] or info['store']['graphDriverName'] != 'vfs':
            raise RuntimeError('Expected rootless Podman with vfs storage')
    image_id = inspect_image(settings, env)
    project, = frontend_projects(settings['datasets'], [task])
    cfg = Config()
    cfg.datasets_dir, cfg.results_dir = settings['datasets'], attempt
    cfg.inference.framework, cfg.inference.model = 'claude_code', settings['config']['model']
    cfg.inference.timeout = settings['config']['task_timeout_seconds']
    cfg.sandbox.image = settings['image']
    engine = InferenceEngine(cfg)
    workspace = engine._get_project_workspace(project)
    engine._copy_project_files(project, workspace)
    for sub in ('trace', 'tmp'):
        (attempt / sub).mkdir()
    os.environ.update(env, V2W_BIND_WORKSPACE=str(workspace), V2W_BIND_TRACE=str(attempt / 'trace'),
                      V2W_STREAM_LOG_DIR=str(attempt), V2W_CONTAINER_SUFFIX=f'cpu-{uuid.uuid4().hex[:12]}')
    sandbox = DurableSandbox(image_name=settings['image'], logger=engine.logger)
    container = await sandbox.create_container(workspace, container_name=engine._generate_container_name(project))
    if not container:
        raise RuntimeError('Could not create the native Actor sandbox')
    try:
        await sandbox.start_container(workspace)
        source = 'import hashlib, json\nfrom pathlib import Path\n' + '\n'.join(
            inspect.getsource(f) for f in (digest, tree, actor_inputs, clock_paths, live_inventory))
        source += '\nprint(json.dumps(live_inventory()))\n'
        code, stdout, stderr = await sandbox.exec_command(workspace, 'python -c ' + shlex.quote(source))
        if code:
            raise RuntimeError(stderr or stdout)
        observed = json.loads(stdout)
        h = Path(env['V2W_H0_DIR']) if env.get('V2W_H0_DIR') else None
        expected = {**actor_inputs(project.path), **expected_h(h), 'workflow_visible': False,
                    'claude_tmpdir': '/claude-tmp', 'claude_tmpfs': True,
                    'actor_clock': False, 'runtime_directory': False, 'runtime_instructions': False}
        copied_matches = sorted(f'{part}/{name}' for part in ('resources', 'prototypes')
                                for name in clock_paths(project.path / part))
        expected.update(workspace_clock_paths=copied_matches, claude_clock_paths=[], tmp_clock_paths=[],
                        file_history_bind=False)
        compare_probe(expected, observed)
        host_control_paths = [name for name in clock_paths(attempt)
                              if not (attempt / name).is_relative_to(workspace)]
        if host_control_paths:
            raise RuntimeError(f'Unexpected Actor control paths: {host_control_paths}')
        if not observed['native_playwright_skill'] or not observed['claude']:
            raise RuntimeError('Native Claude Code or Playwright skill is missing in Actor sandbox')
        return {'task': task, 'task_type': project.task_type, 'status': 'ready', 'workspace': str(workspace),
                'h': str(h) if h else None, 'observed': observed, 'image_id': image_id,
                'engine': settings['engine'], 'rootless_podman': podman, 'host_control_clock_paths': host_control_paths,
                'dataset_clock_paths': copied_matches, 'dependency_seconds': sandbox.dependency_seconds,
                'dependency_log': str(attempt / 'dependency-preflight.log')}
    finally:
        # rm -f also cleans up a partially started --rm container.
        remove = [wrapper, 'rm', '-f', *(['--ignore'] if podman else []), container]
        subprocess.run(remove, check=True, timeout=60, env=env, stdout=subprocess.DEVNULL)


def preflight(env: dict[str, str], tasks: list[str], task: str, output: Path, *, assets=None):
    if task not in tasks:
        raise ValueError(f'Unknown frontend preflight task: {task}')
    if assets is None:
        assets = validate(env, tasks)
    output = output.resolve()
    output.mkdir(exist_ok=True, parents=True)
    attempt = Path(tempfile.mkdtemp(prefix='attempt-', dir=output))
    podman = env['V2W_CONTAINER_ENGINE'] == 'podman'
    explicit = env.get('V2W_JOB_PODMAN_DIR') if podman else None
    if explicit and len(os.fsencode(Path(explicit) / 'run')) > 50:
        explicit = None
    scratch = Path(env.get('SLURM_TMPDIR') or '/tmp')
    if podman and len(os.fsencode(scratch / 'v2w-p-XXXXXXXX/run')) > 50:
        scratch = Path('/tmp')
    store = Path(explicit) if explicit else Path(tempfile.mkdtemp(prefix='v2w-p-', dir=scratch))
    runtime = {**env, 'PATH': str(PORTABLE / 'bin') + os.pathsep + env.get('PATH', os.defpath),
               'PYTHONPATH': str(ACTOR), 'PYTHONDONTWRITEBYTECODE': '1',
               'V2W_PODMAN_ROOT': str(store / 'storage'), 'V2W_PODMAN_RUNROOT': str(store / 'run'),
               'V2W_PODMAN_STORAGE_DRIVER': 'vfs'}
    try:
        subprocess.run([env['V2W_PYTHON'], '-B', __file__, '--probe', task, str(attempt)], check=True, env=runtime)
        receipt = json.loads((attempt / 'container.json').read_text())
        receipt['assets'] = assets
        pending = attempt / 'receipt.tmp'
        pending.write_text(json.dumps(receipt, indent=2) + '\n')
        pending.replace(output / 'receipt.json')
        print(f'CPU preflight passed for {task}: {output / "receipt.json"}', flush=True)
        return receipt
    finally:
        if not explicit and podman:
            # Newly created private storage contains files owned by mapped subuids.
            subprocess.run([str(PORTABLE / 'bin/docker'), 'unshare', 'rm', '-rf', '--', str(store)],
                           check=True, env=runtime, timeout=180)
        if not explicit and store.exists():
            shutil.rmtree(store)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--check-h']:
        print(json.dumps(validate_h(Path(sys.argv[2]))))
    elif sys.argv[1:2] == ['--probe']:
        directory = Path(sys.argv[3])
        result = asyncio.run(run_probe(sys.argv[2], directory))
        (directory / 'container.json').write_text(json.dumps(result, indent=2) + '\n')
    else:
        sys.exit('Use ./l2 preflight MODE')
