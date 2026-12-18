"""Check the Slurm spool entry point and its lifetime for node-local files."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


class BatchScratch(unittest.TestCase):
    def test_slurm_podman_scratch_and_local_docker_cleanup(self):
        for engine in ('docker', 'podman'):
            if engine == 'podman' and os.geteuid() == 0:
                continue
            with self.subTest(engine=engine), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                scratch = base / ('long-path-' * 5)
                scratch.mkdir()
                sentinel = scratch / 'other-job'
                sentinel.touch()
                spool = base / 'slurm_script'
                script = Path(__file__).resolve().parents[1] / 'actor/local_qwen38/portable_l2/batch.sh'
                shutil.copyfile(script, spool)
                portable = base / 'actor/local_qwen38/portable_l2'
                portable.mkdir(parents=True)
                (portable / 'inference.py').write_text(
                    "import os\nfrom pathlib import Path\n"
                    "root = Path(os.environ['V2W_SCRATCH'])\n"
                    "assert Path(os.environ['V2W_PODMAN_ROOT']).parent == root\n"
                    "assert os.environ['V2W_CONTAINER_BIN'] == str(Path.cwd().parent / os.environ['V2W_CONTAINER_ENGINE'])\n"
                    "(root / 'compiled-file').touch()\n"
                    "Path('scratch-used').write_text(str(root))\n"
                    "raise SystemExit(75)\n")
                # Capture the template, keeping even the /tmp fallback inside the fixture.
                mktemp = base / 'mktemp'
                mktemp.write_text('#!/bin/sh\nprintf "%s" "$3" > template\nexec /usr/bin/mktemp -d "$PWD/job-XXXXXXXX"\n')
                mktemp.chmod(0o700)
                (base / engine).symlink_to('/bin/false')
                site = base / 'shard.env'
                values = {'V2W_ROOT': base / 'actor', 'V2W_OUTPUT': base / 'out',
                          'V2W_PYTHON': sys.executable, 'V2W_CONTAINER_ENGINE': engine}
                site.write_text('\n'.join(f'{key}={shlex.quote(str(value))}' for key, value in values.items()))
                env = {'PATH': f'{base}:{os.defpath}', 'SLURM_TMPDIR': str(scratch)}
                if engine == 'podman':
                    env['SLURM_JOB_ID'] = '42'
                result = subprocess.run(['bash', spool, site], cwd=base, env=env,
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 75, result.stderr)
                receipt, = (base / 'out/_control/submissions').glob('*.exit')
                self.assertRegex(receipt.name, r'^42\.exit$' if engine == 'podman' else r'^local-\d+\.exit$')
                self.assertEqual(receipt.read_text(), '75\n')
                template = Path((base / 'template').read_text())
                self.assertEqual(template.parent, Path('/tmp') if engine == 'podman' else scratch)
                self.assertFalse(Path((base / 'actor/scratch-used').read_text()).exists())
                self.assertTrue(sentinel.exists())


class ServeCommand(unittest.TestCase):
    def test_qwen_seed_and_frozen_serving_flags(self):
        import json

        portable = Path(__file__).resolve().parents[1] / 'actor/local_qwen38/portable_l2'
        settings = json.loads((portable / 'config.json').read_text())
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            python = base / 'python'
            python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            python.chmod(0o700)
            key = base / 'fixture'
            key.write_text('fixture')
            options = {'model': 'ACTOR_MODEL', 'dtype': 'DTYPE', 'seed': 'SEED',
                       'max_num_batched_tokens': 'MAX_NUM_BATCHED_TOKENS', 'reasoning_parser': 'REASONING_PARSER',
                       'tool_call_parser': 'TOOL_CALL_PARSER', 'reasoning_effort_map': 'REASONING_EFFORT_MAP',
                       'limit_mm_per_prompt': 'LIMIT_MM_PER_PROMPT'}
            env = {'PATH': os.defpath, 'V2W_MODEL_DIR': str(base / 'model'), 'V2W_API_KEY_FILE': str(key),
                   'V2W_VLLM_PYTHON': str(python), 'CUDA_HOME': str(base)}
            for field, name in options.items():
                value = settings[field]
                env['V2W_' + name] = json.dumps(value) if isinstance(value, dict) else str(value)
            result = subprocess.run(['bash', portable / 'serve.sh'], env=env, capture_output=True, text=True, check=True)
            args = result.stdout.splitlines()
        for flag, value in {'--seed': '20261117', '--dtype': 'bfloat16', '--max-model-len': '262144',
                            '--tensor-parallel-size': '1', '--reasoning-parser': 'qwen3',
                            '--tool-call-parser': 'qwen3_coder'}.items():
            self.assertEqual(args[args.index(flag) + 1], value)
        effort = json.loads(args[args.index('--reasoning-effort-map') + 1])
        self.assertEqual(effort, {'high': 'xhigh', 'max': 'xhigh'})
        self.assertIn('--enable-auto-tool-choice', args)
