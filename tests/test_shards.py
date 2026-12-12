from contextlib import redirect_stderr, redirect_stdout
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
            self.assertIn(f'V2W_CONFIG={shards.PORTABLE}/config.json', shlex.split(Path(cmd[-1]).read_text()))
            job = str(3000 + len(assigned))
            assigned[name] = (job, 'PENDING')
            return job + '\n'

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
        for mode, seconds, wall, slurm in [('no-h-2h', 7200, 9000, '02:30:00'),
                                          ('no-h-10h', 36000, 37800, '10:30:00'),
                                          ('no-h-short', 1, 9000, '02:30:00')]:
            with self.subTest(mode=mode), patch('preflight.preflight') as probe:
                self.cli('preflight', mode, '--timeout', str(seconds))
                env = probe.call_args.args[0]
                self.assertEqual(env['V2W_H0_DIR'], '')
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
                        self.assertIn('V2W_CONFIG=' + str(config), shlex.split(Path(cmd[-1]).read_text()))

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

    def test_default_submit_detects_concurrent_override_during_validation(self):
        self.local_site()

        def select_timeout(*_):
            shards.Run('no-h').prepare_timeout(36000)

        with patch('preflight.validate', side_effect=select_timeout), \
                patch.object(shards, 'queue', side_effect=AssertionError), \
                self.assertRaisesRegex(ValueError, 'Repeat submit'):
            self.cli('submit', 'no-h')

    def test_named_baseline_cannot_pick_up_a_custom_harness_on_retry(self):
        self.local_site()
        with patch('preflight.preflight'):
            self.cli('preflight', 'no-h-2h', '--timeout', '7200')
            with self.assertRaisesRegex(ValueError, 'harness'):
                self.cli('preflight', 'no-h-2h', '--h', str(self.root))

    def test_existing_named_harness_mode_still_requires_h_without_override(self):
        self.local_site()
        with patch('preflight.preflight') as probe:
            with self.assertRaisesRegex(ValueError, 'Pass --h'):
                self.cli('preflight', 'no-h-custom')
            self.cli('preflight', 'no-h-custom', '--h', str(self.root))
            self.assertEqual(probe.call_args.args[0]['V2W_H0_DIR'], str(self.root))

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


if __name__ == '__main__':
    unittest.main()
