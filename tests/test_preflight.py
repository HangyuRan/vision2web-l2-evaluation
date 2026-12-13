import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import preflight
import shards


def validate_harness(path):
    if importlib.util.find_spec('jsonschema'):
        return preflight.validate_h(path)
    # Older benchmark environments use the site's serving Python for schemas.
    if not shards.SITE.is_file():
        raise unittest.SkipTest('Install the benchmark requirements for JSON Schema tests')
    python = shards.Run('no-h').paths['vllm_python']
    proc = subprocess.run([python, '-B', preflight.__file__, '--check-h', path],
                          capture_output=True, text=True)
    if proc.returncode:
        raise ValueError(proc.stderr)
    return json.loads(proc.stdout)


class PreflightTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_frontend_requires_real_actor_inputs_even_when_workflow_exists(self):
        task = self.root / 'frontend' / 'demo'
        (task / 'prototypes').mkdir(parents=True)
        (task / 'workflow.json').write_text('[{"prototype": {"screen": {}}}]')
        (task / 'prototypes/screen.jpg').write_bytes(b'\xff\xd8\xff\xe0fixture\xff\xd9')
        with self.assertRaisesRegex(ValueError, 'prompt.txt'):
            preflight.validate_frontend(self.root, ['demo'])
        (task / 'prompt.txt').write_text('Build a screen')
        self.assertEqual(preflight.validate_frontend(self.root, ['demo'])['prototype_count'], 1)
        (task / 'prototypes/screen.jpg').write_bytes(b'')
        with self.assertRaisesRegex(ValueError, 'screen.jpg'):
            preflight.validate_frontend(self.root, ['demo'])

    def test_truncated_model_shard_detected_without_scanning_tensor_payload(self):
        index = {'w': 'model-00001-of-00001.safetensors'}
        shard = self.root / index['w']
        header = json.dumps({'w': {'dtype': 'U8', 'shape': [3], 'data_offsets': [0, 3]}}).encode()
        shard.write_bytes(len(header).to_bytes(8, 'little') + header + b'xy')
        with self.assertRaisesRegex(ValueError, 'truncated|size'):
            preflight.check_shards(self.root, index)
        with shard.open('ab') as stream:
            stream.write(b'z')
        self.assertEqual(preflight.check_shards(self.root, index), 1)

    def test_incomplete_numbered_shard_set_is_reported(self):
        with self.assertRaisesRegex(ValueError, 'incomplete|Incomplete'):
            preflight.check_shards(self.root, {'w': 'model-00001-of-00002.safetensors'})

    def test_bundled_harnesses_meet_contract_and_hook_schemas(self):
        for name in ('H0', 'H1'):
            with self.subTest(name=name):
                h = preflight.ROOT / 'harnesses' / name
                self.assertEqual(validate_harness(h), {
                    'capabilities': ['desktop-check', 'offline-launch', 'visual-assets'], 'script_count': 4})
                hooks = json.loads((h / 'settings.json').read_text())['hooks']
                self.assertEqual(set(hooks), {'PostToolUse', 'Stop'} if name == 'H1' else {'PostToolUse'})
                self.assertFalse(any(p.name == '__pycache__' or p.suffix == '.pyc' for p in h.rglob('*')))

    def test_engines_and_optional_proxy_python(self):
        with patch.object(shards, 'SITE', shards.ROOT/'configs/site.example.json'):
            run = shards.Run('no-h')
        env = run.env(shards.TASKS, self.root, None)
        self.assertEqual(env['V2W_LITELLM_PYTHON'], str(run.paths['litellm_python']))
        env.update(V2W_PYTHON=sys.executable, V2W_VLLM_PYTHON=sys.executable, V2W_CONTAINER_BIN=sys.executable,
                   V2W_MODEL_DIR=str(self.root), V2W_API_KEY_FILE=str(self.root / 'key'))
        for name in ('key', 'config.json', 'tokenizer.json', 'tokenizer_config.json', 'preprocessor_config.json'):
            (self.root / name).write_text('fixture')
        (self.root / 'model.safetensors.index.json').write_text('{"weight_map":{}}')
        with (patch.object(preflight, 'validate_frontend', return_value={}),
              patch.object(preflight, 'check_shards'), patch.object(preflight, 'check_archive')):
            env['V2W_LITELLM_PYTHON'] = str(self.root / 'key')
            with self.assertRaisesRegex(ValueError, 'V2W_LITELLM_PYTHON'):
                preflight.validate(env, run.tasks)
            env['V2W_LITELLM_PYTHON'] = sys.executable
            preflight.validate(dict(env, V2W_CONTAINER_ENGINE='docker'), run.tasks)
            del env['V2W_LITELLM_PYTHON']
            preflight.validate(dict(env, V2W_CONTAINER_ENGINE='podman'), run.tasks)
            with self.assertRaisesRegex(ValueError, 'Docker'):
                preflight.validate(dict(env, V2W_CONTAINER_ENGINE='other'), run.tasks)

    def test_probe_only_uses_podman_info_and_ignore_with_podman(self):
        import common
        import inference
        import worker

        for engine in ('docker', 'podman'):
            attempt = self.root / engine
            attempt.mkdir()
            settings = dict(engine=engine, datasets=self.root, image='fixture',
                            config=dict(model='fixture', task_timeout_seconds=7200))
            info = {'host': {'security': {'rootless': True}}, 'store': {'graphDriverName': 'vfs'}}
            with (self.subTest(engine=engine), patch.dict(os.environ, {}),
                  patch.object(common, 'load_settings', return_value=settings),
                  patch.object(common, 'frontend_projects', return_value=[Mock()]),
                  patch.object(inference, 'inspect_image'), patch.object(inference, 'container_env', return_value={}),
                  patch.object(worker, 'InferenceEngine'), patch.object(worker, 'DurableSandbox') as sandbox,
                  patch.object(subprocess, 'check_output', return_value=json.dumps(info)) as inspect,
                  patch.object(subprocess, 'run') as remove):
                sandbox.return_value.create_container = AsyncMock(return_value='fixture-id')
                sandbox.return_value.start_container = AsyncMock(side_effect=RuntimeError('start failed'))
                with self.assertRaisesRegex(RuntimeError, 'start failed'):
                    asyncio.run(preflight.run_probe('demo', attempt))
                self.assertEqual(inspect.called, engine == 'podman')
                self.assertEqual(remove.call_args.args[0][1:],
                                 ['rm', '-f', *(['--ignore'] if engine == 'podman' else []), 'fixture-id'])

    def test_probe_storage_fallback_and_cleanup(self):
        long_path = self.root / ('long' * 15)
        for engine in ('podman', 'docker'):
            env = dict(V2W_CONTAINER_ENGINE=engine, V2W_PYTHON=sys.executable, SLURM_TMPDIR=str(long_path))
            output = self.root / engine
            attempt, store = output / 'attempt', output / 'store'
            with (self.subTest(engine=engine), patch.object(tempfile, 'mkdtemp', side_effect=[attempt, store]) as tmp,
                  patch.object(subprocess, 'run', side_effect=[RuntimeError('probe failed'), None]) as invoke):
                with self.assertRaisesRegex(RuntimeError, 'probe failed'):
                    preflight.preflight(env, ['demo'], 'demo', output, assets={})
                self.assertEqual(tmp.call_args.kwargs['dir'], Path('/tmp') if engine == 'podman' else long_path)
                self.assertEqual(invoke.call_count, 2 if engine == 'podman' else 1)
                if engine == 'podman':
                    self.assertIn('unshare', invoke.call_args.args[0])

    def test_h_validates_contract_schema_and_referenced_hook_script(self):
        cap = self.root / 'capabilities/example'
        cap.mkdir(parents=True)
        (self.root / 'orchestrator.md').write_text('Use skills')
        (cap / 'SKILL.md').write_text('Check inputs')
        contract = {'id': 'example', 'description': 'Example', 'scope': ['page'], 'dependencies': [],
                    'interfaces': [], 'runtime_requirements': {'packages': [], 'commands': []}}
        (cap / 'contract.json').write_text(json.dumps(contract))
        self.assertEqual(validate_harness(self.root)['capabilities'], ['example'])
        (cap / 'contract.json').write_text(json.dumps({**contract, 'unexpected': True}))
        with self.assertRaisesRegex(ValueError, 'contract.json'):
            validate_harness(self.root)
        (cap / 'contract.json').write_text(json.dumps(contract))
        (self.root / 'hooks').mkdir()
        hook = {'type': 'command', 'command': 'python /workspace/.claude/hooks/missing.py', 'timeout': 5}
        (self.root / 'settings.json').write_text(json.dumps({'hooks': {'Stop': [{'hooks': [hook]}]}}))
        with self.assertRaisesRegex(ValueError, 'missing.py'):
            validate_harness(self.root)

    def test_unmounted_or_writable_h_cannot_pass_live_probe(self):
        expected = {'h_files': {'/workspace/CLAUDE.md': 'abc'}, 'h_mounts': {'/workspace/CLAUDE.md': 'ro'}}
        with self.assertRaisesRegex(RuntimeError, 'h_mounts'):
            preflight.compare_probe(expected, {**expected, 'h_mounts': {'/workspace/CLAUDE.md': 'rw'}})
        with self.assertRaisesRegex(RuntimeError, 'actor_clock'):
            preflight.compare_probe({'actor_clock': False}, {'actor_clock': True})

    def test_entrypoint_and_symlinks_must_stay_inside_mounted_directory(self):
        skills = self.root / 'capabilities'
        skills.mkdir()
        (self.root / 'offmount.py').write_text('x=1')
        (skills / 'bad.py').symlink_to('../offmount.py')
        with self.assertRaisesRegex(ValueError, 'inside'):
            preflight.contained(skills / 'bad.py', skills)
        with self.assertRaisesRegex(ValueError, 'missing|No such'):
            preflight.contained(skills / 'missing.py', skills)

    def test_searches_nested_control_paths_for_clock_and_runtime_instructions(self):
        nested = self.root / 'a/b'
        nested.mkdir(parents=True)
        (nested / 'Actor-Clock.tmp').touch()
        (nested / 'runtime-claude-extra.md').touch()
        (nested / 'legitimate.txt').touch()
        self.assertEqual(preflight.clock_paths(self.root), ['a/b/Actor-Clock.tmp', 'a/b/runtime-claude-extra.md'])

    def test_python_syntax_is_checked_without_creating_cache(self):
        script = self.root / 'bad.py'
        script.write_text('def oops(:')
        with self.assertRaisesRegex(ValueError, 'bad.py'):
            preflight.check_script(script)
        self.assertFalse((self.root / '__pycache__').exists())


if __name__ == '__main__':
    unittest.main()
