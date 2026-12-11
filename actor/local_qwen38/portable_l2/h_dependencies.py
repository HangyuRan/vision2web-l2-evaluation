"""Prepare the mounted H inside the task's own container."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig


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
    packages = list(dict.fromkeys(declared['packages']))
    commands = list(dict.fromkeys(declared['commands']))
    return contracts, packages, commands


def prepare():
    skills = None if os.environ.get('V2W_NO_CUSTOM_H') == '1' else SKILLS
    if skills is not None and not Path('/workspace/CLAUDE.md').is_file():
        raise FileNotFoundError('H orchestrator is missing: /workspace/CLAUDE.md')
    contracts, packages, commands = requirements(skills)
    print(f'H contracts ({len(contracts)}): {", ".join(p.parent.name for p in contracts)}')
    print(f'Python requirements: {packages}')
    print(f'Command requirements: {commands}')

    env = os.environ.copy()
    cache = Path('/var/cache/v2w-h-pip')
    if cache.is_dir():
        env['PIP_CACHE_DIR'] = str(cache)
    pip = [sys.executable, '-m', 'pip', '--disable-pip-version-check',
           'install', '--no-input', '--retries', '1', '--timeout', '15']
    # Only the disposable task container's package installation is changed.
    if (Path(sysconfig.get_path('stdlib')) / 'EXTERNALLY-MANAGED').is_file():
        pip.append('--break-system-packages')
    subprocess.run([*pip, '--', *packages], env=env, check=True)

    missing = [name for name in commands if not shutil.which(name)]
    if missing:
        raise RuntimeError(f'Missing H runtime commands: {", ".join(missing)}')
    print(f'H dependencies ready in the container default Python: {sys.executable}')


if __name__ == '__main__':
    prepare()
