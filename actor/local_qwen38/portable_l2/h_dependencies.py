"""Prepare the mounted H inside the task's own container."""

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import zipfile


TIMEOUT_SECONDS = 180
SKILLS = Path('/workspace/.claude/skills')


def requirements(skills):
    if skills is not None and not skills.is_dir():
        raise FileNotFoundError(f'H skills directory is missing: {skills}')
    contracts = sorted(skills.glob('*/contract.json')) if skills is not None else []
    declared = {'packages': ['Pillow', 'NumPy'], 'commands': []}
    for path in contracts:
        runtime = json.loads(path.read_text(encoding='utf-8')).get('runtime_requirements', {})
        for kind, collected in declared.items():
            values = runtime.get(kind, [])
            if not isinstance(values, list) or not all(isinstance(item, str) and item.strip()
                                                       for item in values):
                raise ValueError(f'{path}: runtime_requirements.{kind} must be a list of strings')
            collected.extend(item.strip() for item in values)
    packages = list({p.lower(): p for p in declared['packages']}.values())
    commands = list(dict.fromkeys(declared['commands']))
    return contracts, packages, commands


def cached_wheels(cache, target):
    """Expose wheel files and pip's HTTP response bodies to --no-index."""
    from pip._vendor import msgpack

    for path in sorted(cache.rglob('*')):
        if not path.is_file():
            continue
        if path.suffix == '.whl':
            if not (target / path.name).exists():
                (target / path.name).symlink_to(path)
            continue
        if path.suffix == '.body':
            body = path.read_bytes()
        elif path.relative_to(cache).parts[0] == 'http':
            # pip 23 stores the body inside CacheControl's msgpack envelope.
            with path.open('rb') as stream:
                if stream.read(5) != b'cc=4,':
                    continue
                body = msgpack.unpack(stream, raw=False)['response']['body']
        else:
            continue
        if not body.startswith(b'PK'):
            continue
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            for name in archive.namelist():
                if name.endswith('.dist-info/WHEEL') and name.count('/') == 1:
                    dist = name.removesuffix('.dist-info/WHEEL')
                    tags = archive.read(name).decode().splitlines()
                    tag = next(line[5:] for line in tags if line.startswith('Tag: '))
                    wheel = target / f'{dist}-{tag}.whl'
                    if wheel.parent == target and not wheel.exists():
                        wheel.write_bytes(body)
                    break


def prepare():
    from pip._vendor.packaging.requirements import Requirement

    current = os.getenv('V2W_CURRENT_H')
    if os.getenv('V2W_NO_CUSTOM_H') == '1':
        skills = None
    elif current:
        skills = Path(current) / 'capabilities'
    else:
        skills = SKILLS
        if not Path('/workspace/CLAUDE.md').is_file():
            raise FileNotFoundError('H orchestrator is missing: /workspace/CLAUDE.md')
    contracts, packages, commands = requirements(skills)
    print(f'H contracts ({len(contracts)}): {", ".join(p.parent.name for p in contracts)}')
    print(f'Python requirements: {packages}')
    print(f'Command requirements: {commands}')

    for package in packages:
        req = Requirement(package)
        if req.url or req.marker:
            raise ValueError(f'Expected a distribution name and optional version constraint: {package}')
    # Rollouts may persist /tmp on Lustre. Keep pip's scratch files container-local.
    os.environ['TMPDIR'] = '/var/tmp'
    pip = [sys.executable, '-m', 'pip', '--disable-pip-version-check']
    install = [*pip, 'install', '--no-input', '--no-compile', '--root-user-action=ignore',
               '--retries', '1', '--timeout', '15']
    if (Path(sysconfig.get_path('stdlib')) / 'EXTERNALLY-MANAGED').is_file():
        install.append('--break-system-packages')
    cache = Path('/var/cache/v2w-h-pip')
    with tempfile.TemporaryDirectory() as wheels:
        if cache.is_dir():
            cached_wheels(cache, Path(wheels))
            install.extend(['--no-index', '--find-links', wheels])
        subprocess.run([*install, '--', *packages], check=True)
    subprocess.run([*pip, 'check'], check=True)
    subprocess.run(['python3', '-c', 'import PIL, numpy'], check=True)

    missing = [name for name in commands if not shutil.which(name)]
    if missing:
        raise RuntimeError(f'Missing H runtime commands: {", ".join(missing)}')
    print(f'H dependencies ready in the container default Python: {sys.executable}')


if __name__ == '__main__':
    prepare()
