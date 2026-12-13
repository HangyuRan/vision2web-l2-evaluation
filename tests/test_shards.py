from contextlib import redirect_stderr, redirect_stdout
import fcntl
from io import StringIO
import json
from pathlib import Path
import runpy
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

import shards


class ShardsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.object(shards, "SITE", shards.ROOT/"configs/site.example.json"))
        self.root = Path(tmp.name).resolve()
        self.tasks = shards.TASKS.read_text().splitlines()

    def test_manifest_split(self):
        groups = shards.groups(self.root, self.tasks)
        self.assertEqual([len(tasks) for _, tasks in groups], [8] * 8 + [2])
        self.assertEqual([d.name for d, _ in groups], [f'shard-{i:02}' for i in range(1,10)])
        self.assertEqual(sorted(set(self.tasks)), self.tasks)

    def test_submit_records_and_reuses_queued_jobs(self):
        run = shards.Run('no-h')
        run.base = self.root
        assigned = {}

        def submit(cmd, **kw):
            self.assertNotIn('--wait', cmd)
            self.assertIn('--time=02:30:00', cmd)
            self.assertIn('--gres=gpu:4', cmd)
            name = next(item.split('=',1)[1] for item in cmd if item.startswith('--job-name='))
            self.assertNotIn(name, assigned)
            self.assertIn(f'V2W_CONFIG={run.saved_config}', shlex.split(Path(cmd[-1]).read_text()))
            job = str(3000 + len(assigned))
            assigned[name] = (job, 'PENDING')
            return job + '\n'

        run.prepare(None, lambda *_: None)
        with patch.object(shards, 'queue', side_effect=lambda: dict(assigned)), \
                patch.object(shards.subprocess, 'check_output', side_effect=submit):
            shards.submit(run)
            self.assertEqual(len(assigned), 9)
            # Recover a job accepted before its ID reached disk.
            (self.root/'shards/shard-01/job-id').unlink()
            shards.submit(run)
            self.assertEqual((self.root/'shards/shard-01/job-id').read_text(), '3000\n')

    def cli(self, *args):
        with patch.object(sys, 'argv', ['l2', *args]):
            runpy.run_path(str(shards.ROOT/'l2'))['main']()

    def local_site(self):
        site = shards.read(shards.SITE)
        site['storage_root'] = str(self.root)
        path = self.root/'site.json'
        path.write_text(json.dumps(site))
        self.enterContext(patch.object(shards, 'SITE', path))

    def test_timeout_comparison_uses_same_config_in_probe_and_every_job(self):
        self.local_site()
        default = shards.read(shards.PORTABLE/'config.json')
        budgets = [('2h', 7200, 9000, '02:30:00'), ('10h', 36000, 37800, '10:30:00')]
        cases = [(f'{condition}-{suffix}', seconds, wall, slurm)
                 for condition in ('no-h', 'h0', 'h1') for suffix, seconds, wall, slurm in budgets]
        for mode, seconds, wall, slurm in [*cases, ('no-h-short', 1, 1801, '00:30:01')]:
            with self.subTest(mode=mode), patch('preflight.validate'), patch('preflight.preflight') as probe:
                self.cli('preflight', mode, '--timeout', str(seconds))
                env = probe.call_args.args[0]
                expected = '' if mode.startswith('no-h') else str(self.root/'runs'/mode/'h-used')
                self.assertEqual(env['V2W_H0_DIR'], expected)
                config = Path(env['V2W_CONFIG'])
                self.assertTrue(config.is_relative_to(self.root/'runs'/mode))
                self.assertEqual(shards.read(config), dict(default, task_timeout_seconds=seconds, wall_seconds=wall))
                with patch('preflight.validate'), patch.object(shards, 'queue', return_value={}), \
                        patch.object(shards.subprocess, 'check_output', return_value='123\n') as sbatch:
                    self.cli('submit', mode, '--timeout', str(seconds))
                    self.assertEqual(sbatch.call_count, 9)
                    for call in sbatch.call_args_list:
                        cmd = call.args[0]
                        self.assertIn('--time=' + slurm, cmd)
                        settings = shlex.split(Path(cmd[-1]).read_text())
                        self.assertIn('V2W_CONFIG=' + str(config), settings)
                        self.assertIn('V2W_H0_DIR=' + expected, settings)

    def test_submit_reuses_saved_timeout_and_rejects_changes_before_queue(self):
        self.local_site()
        with patch('preflight.validate'), patch.object(shards, 'queue', return_value={}), \
                patch.object(shards.subprocess, 'check_output', return_value='123\n') as sbatch:
            self.cli('submit', 'no-h-10h', '--timeout', '36000')
            self.cli('submit', 'no-h-10h')
            self.assertIn('--time=10:30:00', sbatch.call_args.args[0])
        with patch.object(shards, 'queue', side_effect=AssertionError('queued before checking timeout')):
            for action in ('preflight', 'submit'):
                with self.subTest(action=action), self.assertRaisesRegex(ValueError, 'new mode'):
                    self.cli(action, 'no-h-10h', '--timeout', '7200')

    def test_existing_default_shards_reject_override(self):
        self.local_site()
        base = self.root/'runs/no-h/shards/shard-01'
        base.mkdir(parents=True)
        (base/'site.env').write_text(f'V2W_CONFIG={shards.PORTABLE}/config.json\n')
        with patch('preflight.validate'), patch.object(shards, 'queue', side_effect=AssertionError), \
                self.assertRaisesRegex(ValueError, 'new mode'):
            self.cli('submit', 'no-h', '--timeout', '36000')
        self.assertFalse((base.parent.parent/'actor-config.json').exists())

    def test_inferred_harnesses_and_explicit_precedence(self):
        self.local_site()
        for mode, expected in [('no-h', None), ('NO-H-2h', None), ('no-h-2h', None), ('no-h-10h', None),
                               ('h0', 'H0'), ('H0', 'H0'), ('h1', 'H1'), ('H1', 'H1'),
                               ('h0-2h', 'H0'), ('h1-10h', 'H1'), ('H1-preflight-smoke', 'H1')]:
            with self.subTest(mode=mode):
                harness = shards.Run(mode).selected_h()
                self.assertEqual(harness, shards.ROOT/'harnesses'/expected if expected else None)
        external = shards.ROOT/'harnesses/H0'
        self.assertEqual(shards.Run('h1-test', external).selected_h(), external)
        self.assertEqual(shards.Run('custom', external).selected_h(), external)
        for mode in ('custom', 'h2', 'H3-2h', 'h4'):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, 'Pass --h /path/to/H'):
                shards.Run(mode).selected_h()

    def test_resume_prefers_snapshot_and_verifies_hash(self):
        self.local_site()
        for mode in ('custom', 'h1-10h', 'h2'):
            with self.subTest(mode=mode), patch('preflight.validate'), patch('preflight.preflight') as probe:
                self.cli('preflight', mode, '--h', str(shards.ROOT/'harnesses/H0'), '--timeout', '36000')
                run = shards.Run(mode)
                snapshot = run.base/'h-used'
                self.assertEqual(run.selected_h(), snapshot)
                self.assertEqual(shards.read(run.base/'mode.json')['harness_sha256'], shards.harness_hash(snapshot))
                self.cli('preflight', mode)
                self.assertEqual(probe.call_args.args[0]['V2W_H0_DIR'], str(snapshot))
                (snapshot/'orchestrator.md').write_text('changed')
                with self.assertRaisesRegex(ValueError, 'harness'):
                    self.cli('submit', mode)

    def test_failed_validation_leaves_no_frozen_settings(self):
        self.local_site()
        run = shards.Run('h0')
        with patch('preflight.validate', side_effect=ValueError('invalid')), self.assertRaisesRegex(ValueError, 'invalid'):
            self.cli('submit', 'h0')
        for name in ('h-used', 'actor-config.json', 'mode.json', 'shards'):
            self.assertFalse((run.base/name).exists())

    def test_scheduler_default_invalid_and_changed(self):
        self.local_site()
        site = shards.read(shards.SITE)
        del site['scheduler']
        shards.SITE.write_text(json.dumps(site))
        run = shards.Run('no-h')
        self.assertEqual(run.scheduler, 'slurm')
        run.prepare(None, lambda *_: None)
        self.assertEqual(shards.read(run.base/'mode.json')['scheduler'], 'slurm')
        shards.SITE.write_text(json.dumps(dict(site, scheduler='local')))
        with self.assertRaisesRegex(ValueError, 'new mode'):
            shards.Run('no-h').prepare(None, lambda *_: None)
        shards.SITE.write_text(json.dumps(dict(site, scheduler='other')))
        with self.assertRaisesRegex(ValueError, 'scheduler'):
            shards.Run('no-h')

    def test_preflight_freezes_harness_and_rejects_incompatible_resume(self):
        self.local_site()
        with patch('preflight.validate'), patch('preflight.preflight') as probe:
            self.cli('preflight', 'h1-2h')
            root = self.root/'runs/h1-2h'
            self.assertEqual(probe.call_args.args[0]['V2W_H0_DIR'], str(root/'h-used'))
            self.assertEqual(shards.read(root/'mode.json')['mode'], 'h1-2h')
            self.assertEqual(shards.read(root/'actor-config.json')['task_timeout_seconds'], 7200)
            with self.assertRaisesRegex(ValueError, 'harness'):
                self.cli('preflight', 'h1-2h', '--h', str(shards.ROOT/'harnesses/H0'))
            self.cli('preflight', 'no-h')
            with self.assertRaisesRegex(ValueError, 'harness'):
                self.cli('preflight', 'no-h', '--h', str(shards.ROOT/'harnesses/H1'))

    def test_local_submit_runs_shards_without_slurm_and_skips_completed_work(self):
        self.local_site()
        site = shards.read(shards.SITE)
        site['scheduler'] = 'local'
        shards.SITE.write_text(json.dumps(site))
        run = shards.Run('h1-10h')
        run.prepare(36000, lambda *_: None)
        group, names = shards.groups(run.base, run.tasks)[0]
        state = group/'inference/_control/state.json'
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({'projects': {name: {'status': 'success'} for name in names}}))
        with patch.object(shards, 'queue', side_effect=AssertionError('local must not call Slurm')), \
                patch.object(shards.subprocess, 'run') as batch:
            batch.return_value.returncode = 0
            self.assertEqual(shards.submit(run), 0)
        self.assertEqual(batch.call_count, 8)
        self.assertFalse((group/'site.env').exists())
        for call in batch.call_args_list:
            script, site_env = call.args[0]
            self.assertEqual(Path(script).name, 'batch.sh')
            settings = shlex.split(Path(site_env).read_text())
            self.assertIn(f'V2W_H0_DIR={run.base}/h-used', settings)
            self.assertIn(f'V2W_CONFIG={run.saved_config}', settings)
            self.assertEqual(shards.read(run.saved_config)['task_timeout_seconds'], 36000)

    def test_local_status_reports_live_inference_lock(self):
        self.local_site()
        site = shards.read(shards.SITE)
        site['scheduler'] = 'local'
        shards.SITE.write_text(json.dumps(site))
        run = shards.Run('no-h')
        group = shards.groups(run.base, run.tasks)[0][0]
        lock_path = group/'inference/_control/run.lock'
        lock_path.parent.mkdir(parents=True)
        (group/'job-id').write_text('local-42\n')
        with lock_path.open('a') as lock, redirect_stdout(StringIO()) as stdout:
            fcntl.flock(lock, fcntl.LOCK_EX)
            shards.status(run)
            self.assertIn('RUNNING', stdout.getvalue())
        with redirect_stdout(StringIO()) as stdout:
            shards.status(run)
            self.assertIn('STOPPED', stdout.getvalue())

    def test_invalid_timeout_rejected_by_cli(self):
        for action in ('preflight', 'submit'):
            for value in ('0', '-1', '1.5'):
                with self.subTest(action=action, value=value), redirect_stderr(StringIO()) as err:
                    with self.assertRaises(SystemExit):
                        self.cli(action, 'no-h', '--timeout', value)
                    self.assertIn('positive integer', err.getvalue())

    def test_collect_all_hard_links_and_terminal_gate(self):
        run = shards.Run('no-h')
        run.base = self.root
        for group, names in shards.groups(self.root, self.tasks):
            out = group/'inference'
            projects = {}
            rows = []
            for name in names:
                directory = out/'_control/attempts'/name/'1'
                directory.mkdir(parents=True)
                (directory/'receipt.json').write_text('{}')
                workspace = out/shards.WORKSPACES/name
                workspace.mkdir(parents=True)
                (workspace/'start.sh').touch()
                projects[name] = {'status': 'success', 'attempts': [{'number':1, 'directory':str(directory)}]}
                rows.append({'id':name,'status':'success','start_script':True,'workspace':str(workspace),
                             'attempts':[{'directory':str(directory),'stream':str(directory/'actor-stream.jsonl'),
                                          'native_trajectory':[str(directory/'trace/output.jsonl')]}]})
            (out/'_control/state.json').write_text(json.dumps({'projects':projects}))
            (out/'report.json').write_text(json.dumps(rows))
            (out/'_control/experiment.json').write_text(json.dumps(
                {'model':shards.MODEL,'task':'frontend','projects':names}))
        state = out/'_control/state.json'
        data = state.read_bytes()
        projects[names[-1]]['status'] = 'running'
        state.write_text(json.dumps({'projects':projects}))
        with self.assertRaises(ValueError):
            shards.collect(run)
        self.assertFalse((self.root/'inference').exists())
        state.write_bytes(data)
        shards.collect(run)
        shards.collect(run)
        dst = self.root/'inference'
        self.assertEqual(list(json.loads((dst/'_control/state.json').read_text())['projects']), self.tasks)
        self.assertEqual([r['id'] for r in json.loads((dst/'report.json').read_text())], self.tasks)
        read_attempt = json.loads((dst/'report.json').read_text())[0]['attempts'][0]['directory']
        self.assertIn(str(dst), read_attempt)
        self.assertNotIn('/shards/', read_attempt)
        self.assertEqual(json.loads((dst/'_control/experiment.json').read_text())['projects'], self.tasks)
        for group, names in shards.groups(self.root, self.tasks):
            for name in names:
                for path in (shards.WORKSPACES/name/'start.sh', Path('_control/attempts')/name/'1/receipt.json'):
                    self.assertTrue((dst/path).samefile(group/'inference'/path))
                    self.assertFalse((dst/path).is_symlink())

    def test_collect_preserves_executable_when_docker_ownership_blocks_hard_links(self):
        workspace = self.root/'workspace'
        workspace.mkdir()
        script = workspace/'start.sh'
        script.write_text('#!/bin/sh\nexit 0\n')
        script.chmod(0o755)
        with patch.object(shards.os, 'link', side_effect=PermissionError):
            shards.link_tree(workspace, self.root/'collected')
        copy = self.root/'collected/start.sh'
        self.assertEqual(copy.read_bytes(), script.read_bytes())
        self.assertEqual(copy.stat().st_mode, script.stat().st_mode)


if __name__ == '__main__':
    unittest.main()
