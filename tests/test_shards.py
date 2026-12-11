from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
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
            self.assertTrue(Path(cmd[-1]).is_file())
            job = str(3000 + len(assigned))
            assigned[name] = (job, 'PENDING')
            return job + '\n'

        with patch.object(shards, 'queue', side_effect=lambda: dict(assigned)), patch.object(shards.subprocess, 'check_output', side_effect=submit):
            shards.submit(run)
            self.assertEqual(len(assigned), 9)
            # Recover a job accepted before its ID reached disk.
            (self.root/'shards/shard-01/job-id').unlink()
            shards.submit(run)
            self.assertEqual((self.root/'shards/shard-01/job-id').read_text(), '3000\n')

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
