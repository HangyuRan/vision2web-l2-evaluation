"""Local and Slurm submission, progress and hard-linked collection for Vision2Web Level 2."""
from collections import Counter
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
ACTOR = ROOT/'actor'
PORTABLE = ACTOR/'local_qwen38/portable_l2'
TASKS = ROOT/'configs/tasks_66.txt'
SITE = ROOT/'configs/site.local.json'
MODEL = 'Qwen3.8-27B'
WORKSPACES = Path('frontend/claude_code')/MODEL
TERMINAL = {'success', 'failed', 'timeout'}


def read(path):
    return json.loads(path.read_text())


def write(path, data):
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    os.replace(tmp.name, path)


def freeze(path, data):
    if not path.exists():
        write(path, data)
    elif path.read_text() != data:
        raise ValueError(f'Run settings changed at {path}. Use a new mode.')


@contextmanager
def locked(base):
    base.mkdir(parents=True, exist_ok=True)
    with (base/'controller.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def groups(base, tasks):
    return [(base/'shards'/f'shard-{i//8 + 1:02}', tasks[i:i+8]) for i in range(0, len(tasks), 8)]


class Run:
    def __init__(self, mode, harness=None):
        if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', mode):
            raise ValueError('Use a mode name containing letters, digits, hyphens or underscores.')
        if not SITE.is_file():
            raise ValueError('Copy configs/site.example.json to configs/site.local.json and set your site paths.')
        self.site = read(SITE)
        self.scheduler = self.site.get('scheduler', 'slurm')
        if self.scheduler not in ('local', 'slurm'):
            raise ValueError('Set scheduler to local or slurm.')
        self.storage = (SITE.parent/self.site['storage_root']).absolute()
        self.paths = {key: self.storage/value for key, value in self.site['paths'].items()}
        self.mode = mode
        self.base = self.storage/'runs'/mode
        self.timeout_config = None
        self.walltime = '02:30:00'
        self.harness = harness
        self.tasks = TASKS.read_text().splitlines()
        if self.tasks != sorted(set(self.tasks)) or len(self.tasks) != 66:
            raise ValueError(f'Expected 66 sorted distinct tasks at {TASKS}')

    def selected_h(self):
        prefix = self.mode.lower().split('-', 1)[0]
        if self.harness is not None:
            source = Path(self.harness).resolve()
        elif (self.base/'h-used').is_dir():
            return self.base/'h-used'
        elif self.mode.lower() == 'no-h' or self.mode.lower().startswith('no-h-'):
            return None
        elif re.fullmatch(r'h[0-4]', prefix):
            bundles = ROOT/'harnesses'
            source = bundles/prefix.upper()
            if not source.is_dir():
                names = sorted(p.name for p in bundles.glob('H[0-4]') if p.is_dir())
                raise ValueError(f'{prefix.upper()} is not bundled. Available under harnesses/: '
                                 f'{", ".join(names) or "none"}. Pass --h /path/to/H for {self.mode}.')
        else:
            raise ValueError(f'Pass --h /path/to/H for mode {self.mode}.')
        if not source.is_dir():
            raise ValueError(f'Harness must be a directory: {source}')
        return source

    @property
    def saved_config(self):
        return self.base/'actor-config.json'

    def prepare(self, timeout, validate):
        """Validate before freezing a mode and use the same snapshot for probe and jobs."""
        source = self.selected_h()
        saved = self.saved_config
        dst = self.base/'h-used'
        manifest = self.base/'mode.json'
        with locked(self.base), tempfile.TemporaryDirectory(dir=self.base, prefix='.prepare-') as tmp:
            if saved.exists():
                config = read(saved)
                if timeout is not None and config['task_timeout_seconds'] != timeout:
                    raise ValueError(f'{self.mode} uses {config["task_timeout_seconds"]} seconds/task. Use a new mode.')
            elif (self.base/'shards').exists():
                raise ValueError('This mode already has shards without frozen settings. Use a new mode.')
            else:
                config = read(PORTABLE/'config.json')
                if timeout is not None:
                    config['wall_seconds'] += timeout - config['task_timeout_seconds']
                    config['task_timeout_seconds'] = timeout
            fingerprint = harness_hash(source) if source else None
            mode = {'mode': self.mode, 'scheduler': self.scheduler,
                    'harness': 'h-used' if source else None, 'harness_sha256': fingerprint,
                    'task_timeout_seconds': config['task_timeout_seconds']}
            if manifest.exists() and read(manifest) != mode:
                raise ValueError(f'{self.mode} has different saved harness or run settings. Use a new mode.')
            if dst.exists() and (not source or harness_hash(dst) != fingerprint):
                raise ValueError(f'{self.mode} conflicts with its saved harness. Use a new mode.')
            staged = dst if dst.exists() else None
            if source and staged is None:
                staged = Path(tmp)/'H'
                shutil.copytree(source, staged, symlinks=True)
                if harness_hash(staged) != fingerprint:
                    raise ValueError('Harness changed during snapshot. Retry with a stable source.')
            validate(self.env(TASKS, self.base/'inference', staged), self.tasks)
            if staged and staged != dst:
                staged.rename(dst)
            freeze(saved, json.dumps(config, indent=2) + '\n')
            freeze(manifest, json.dumps(mode, indent=2) + '\n')
        self.timeout_config = saved
        hours, remainder = divmod(config['wall_seconds'], 3600)
        minutes, seconds = divmod(remainder, 60)
        self.walltime = f'{hours:02}:{minutes:02}:{seconds:02}'
        return dst if source else None

    def env(self, task_list, output, h):
        c = self.site['container']
        env = {'V2W_ROOT':ACTOR, 'V2W_CONFIG':self.timeout_config or PORTABLE/'config.json', 'V2W_OUTPUT':output,
               'V2W_TASK_LIST':task_list, 'V2W_H0_DIR':h or '', 'V2W_ACTOR_MODEL':MODEL,
               'V2W_CONTAINER_ENGINE':c['engine'], 'V2W_CONTAINER_BIN':c['binary'],
               'V2W_SANDBOX_IMAGE':c['image'], 'V2W_ACTOR_HOST':c['actor_host'],
               'CONTAINERS_CONF':ROOT/'configs/containers.conf', 'V2W_PODMAN_STORAGE_DRIVER':'vfs'}
        for key, var in {'model':'MODEL_DIR', 'datasets':'DATASETS_DIR', 'benchmark_python':'PYTHON',
                         'vllm_python':'VLLM_PYTHON', 'local_key':'API_KEY_FILE', 'pip_cache':'H_PIP_CACHE',
                         'image_archive':'IMAGE_ARCHIVE'}.items():
            env['V2W_'+var] = self.paths[key]
        if 'litellm_python' in self.paths:
            env['V2W_LITELLM_PYTHON'] = self.paths['litellm_python']
        return {k:str(v) for k,v in env.items()}


def clean_env(scoring=False):
    env = {k:v for k,v in os.environ.items() if not k.startswith(('V2W_', 'ANTHROPIC_', 'CLAUDE_CODE_', 'OPENAI_'))
           and not k.endswith(('_API_KEY', '_AUTH_TOKEN')) and k not in ('HF_TOKEN','HUGGING_FACE_HUB_TOKEN')}
    if scoring:
        for k in ('OPENAI_API_KEY', 'V2W_OPENAI_API_KEY'):
            if k in os.environ:
                env[k] = os.environ[k]
    return env


def queue():
    rows = subprocess.check_output(['squeue','--me','--noheader','--format=%i|%j|%T'], text=True)
    jobs = {}
    for line in rows.splitlines():
        job, name, state = line.strip().split('|')
        jobs[name] = (job, state)
    return jobs


def job_name(run, group):
    tag = hashlib.sha256(str(run.base).encode()).hexdigest()[:8]
    return f'v2w-l2-{run.mode}-{tag}-{group.name[-2:]}'


def state(group):
    path = group/'inference/_control/state.json'
    return read(path)['projects'] if path.exists() else {}


def terminal(records, names):
    return set(records) == set(names) and all(row['status'] in TERMINAL for row in records.values())


def harness_hash(root):
    digest = hashlib.sha256()
    for path in sorted(root.rglob('*')):
        digest.update(json.dumps([path.relative_to(root).as_posix(), path.lstat().st_mode]).encode())
        if path.is_symlink():
            digest.update(json.dumps(os.readlink(path)).encode())
        elif path.is_file():
            with path.open('rb') as stream:
                digest.update(hashlib.file_digest(stream, 'sha256').digest())
        elif not path.is_dir():
            raise ValueError(f'Unsupported file type in harness: {path}')
    return digest.hexdigest()


def submit(run):
    with locked(run.base):
        mode = read(run.base/'mode.json')
        h = run.base/mode['harness'] if mode['harness'] else None
        if h and (not h.is_dir() or harness_hash(h) != mode['harness_sha256']):
            raise ValueError('Saved harness is missing or changed. Restore the snapshot or use a new mode.')
        jobs = queue() if run.scheduler == 'slurm' else {}
        settings = run.site.get('slurm', {})
        local_failed = False
        for group, names in groups(run.base, run.tasks):
            if terminal(state(group), names):
                print(group.name, 'complete')
                continue
            name = job_name(run, group)
            output = group/'inference'
            logs = output/'logs'
            logs.mkdir(parents=True, exist_ok=True)
            env_file, task_file = group/'site.env', group/'tasks.txt'
            freeze(task_file, ''.join(n+'\n' for n in names))
            env = run.env(task_file, output, h)
            freeze(env_file, ''.join(f'{k}={shlex.quote(v)}\n' for k,v in env.items()))
            if run.scheduler == 'local':
                job = f'local-{os.getpid()}'
                write(group/'job-id', job+'\n')
                print(group.name, job, 'RUNNING', flush=True)
                with (logs/f'inference-{job}.log').open('a') as log:
                    result = subprocess.run([str(PORTABLE/'batch.sh'), str(env_file)], env=clean_env(),
                                            stdout=log, stderr=subprocess.STDOUT)
                print(group.name, job, f'EXIT {result.returncode}', flush=True)
                local_failed |= result.returncode != 0
                continue
            if name in jobs:
                job, job_state = jobs[name]
            else:
                cmd = ['sbatch', '--parsable', f'--job-name={name}', '--nodes=1', '--ntasks=1',
                       '--gres=gpu:4', f'--time={run.walltime}', f'--partition={settings["partition"]}',
                       f'--mem={settings["memory"]}',
                       f'--cpus-per-task={settings["cpus"]}', f'--chdir={ROOT}',
                       f'--output={logs}/inference-%j.log', f'--error={logs}/inference-%j.err']
                if settings.get('account'):
                    cmd.append('--account='+settings['account'])
                if settings.get('qos'):
                    cmd.append('--qos='+settings['qos'])
                cmd.extend([str(PORTABLE/'batch.sh'), str(env_file)])
                job = subprocess.check_output(cmd, text=True, env=clean_env()).strip().split(';')[0]
                if not job.isdecimal():
                    raise RuntimeError(f'Unexpected sbatch response for {group.name}: {job!r}')
                job_state = 'SUBMITTED'
            write(group/'job-id', job+'\n')
            print(group.name, job, job_state, flush=True)
        return 2 if local_failed else 0


def local_status(group):
    try:
        with (group/'inference/_control/run.lock').open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 'RUNNING'
    except FileNotFoundError:
        pass
    return 'STOPPED'


def status(run):
    jobs = queue() if run.scheduler == 'slurm' else {}
    print(f'{"shard":<9} {"job":<15} {"scheduler":<13} pending running success timeout failed start.sh')
    total = Counter()
    for group, names in groups(run.base, run.tasks):
        saved = group/'job-id'
        records = state(group)
        job, label = jobs.get(job_name(run, group), ('-', '-'))
        if job == '-' and saved.exists():
            job = saved.read_text().strip()
            if terminal(records, names):
                label = 'COMPLETE'
            else:
                label = local_status(group) if run.scheduler == 'local' else 'OFF-QUEUE'
        rows = {r['id']:r for r in read(group/'inference/report.json')} if (group/'inference/report.json').exists() else {}
        counts = Counter()
        for name in names:
            record = records.get(name) or rows.get(name, {})
            s = record.get('status','pending')
            counts[s if s in TERMINAL or s == 'running' else 'pending'] += 1
            counts['start'] += (rows[name]['start_script'] if name in rows else
                                (group/'inference'/WORKSPACES/name/'start.sh').is_file())
        total.update(counts)
        print_counts(group.name, job, label, counts)
    print_counts('TOTAL', '', '', total)


def print_counts(shard, job, label, c):
    print(f'{shard:<9} {job:<15} {label:<13} {c["pending"]:7} {c["running"]:7} {c["success"]:7} '
          f'{c["timeout"]:7} {c["failed"]:6} {c["start"]:8}')


def link_file(source, target):
    try:
        os.link(source, target)
    except PermissionError:
        # Linux can forbid hard links to readable files created by rootful Docker.
        shutil.copy2(source, target)


def link_tree(source, target):
    """Collect regular files and preserve safe relative links within the tree."""
    root = source.resolve(strict=True)
    def visit(directory, dst, parents):
        dst.mkdir(parents=True)
        for entry in directory.iterdir():
            child = dst/entry.name
            if entry.is_symlink():
                try:
                    real = entry.resolve(strict=True)
                except (FileNotFoundError, NotADirectoryError, RuntimeError):
                    continue
                if not real.is_relative_to(root) or real in parents:
                    continue
                target = os.readlink(entry)
                if not Path(target).is_absolute():
                    os.symlink(target, child)
                elif real.is_file():
                    link_file(real, child)
                continue
            if entry.is_dir():
                visit(entry, child, parents | {entry})
            elif entry.is_file():
                link_file(entry, child)
        shutil.copystat(directory, dst)

    visit(root, target, {root})


def relocated(value, source, target):
    if isinstance(value, dict):
        return {k:relocated(v,source,target) for k,v in value.items()}
    if isinstance(value, list):
        return [relocated(v,source,target) for v in value]
    if isinstance(value, str) and value.startswith(str(source)+'/'):
        return str(target)+value[len(str(source)):]
    return value


def collect(run):
    output = run.base/'inference'
    with locked(run.base):
        parts = []
        protocol = None
        for group,names in groups(run.base,run.tasks):
            records = state(group)
            if not terminal(records,names):
                raise ValueError(f'{group.name} has unfinished tasks')
            src = group/'inference'
            report = src/'report.json'
            if not report.is_file():
                # The allocation can end after its final state write.
                subprocess.run([run.paths['benchmark_python'],PORTABLE/'actor_report.py',
                                '--results',src,'--model',MODEL,'--output',report],check=True)
            rows = read(report)
            if ([r['id'] for r in rows] != names or
                    any(r['status'] != records[r['id']]['status'] for r in rows)):
                raise ValueError(f'{report} disagrees with shard state')
            experiment = read(src/'_control/experiment.json')
            if experiment.pop('projects') != names or experiment['model'] != MODEL or experiment['task'] != 'frontend':
                raise ValueError(f'Unexpected protocol at {src}')
            if protocol is not None and protocol != experiment:
                raise ValueError(f'Shard protocol differs at {src}')
            protocol = experiment
            parts.append((src.resolve(), names, records, rows))
        if output.exists():
            if [r['id'] for r in read(output/'report.json')] != run.tasks:
                raise ValueError(f'Invalid collection at {output}')
            print(output/'report.json')
            return
        with tempfile.TemporaryDirectory(dir=run.base, prefix='.collect-') as tmp:
            staged = Path(tmp)/'inference'
            projects, rows = {}, []
            for src, names, records, report in parts:
                for name in names:
                    for path in (WORKSPACES/name, Path('_control/attempts')/name):
                        link_tree(src/path, staged/path)
                    projects[name] = relocated(records[name],src,output)
                rows.extend(relocated(report,src,output))
            write(staged/'_control/experiment.json',json.dumps({**protocol,'projects':run.tasks},indent=2)+'\n')
            (staged/'_control/run.lock').touch()
            write(staged/'_control/state.json',json.dumps({'projects':projects}, indent=2)+'\n')
            write(staged/'report.json',json.dumps(rows,indent=2)+'\n')
            staged.rename(output)
        print(output/'report.json')
