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
    @unittest.skipIf(os.geteuid() == 0, 'Actor batch requires rootless execution')
    def test_cleanup_only_owns_generated_job_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sentinel = base / 'other-job'
            sentinel.touch()
            spool = base / 'slurm_script'
            script = Path(__file__).resolve().parents[1] / 'actor/local_qwen38/portable_l2/batch.sh'
            shutil.copyfile(script, spool)
            portable = base / 'actor/local_qwen38/portable_l2'
            portable.mkdir(parents=True)
            (portable / 'inference.py').write_text(
                "import os\nfrom pathlib import Path\n"
                "root = Path(os.environ['V2W_SCRATCH'])\n"
                "assert root.parent == Path(os.environ['SLURM_TMPDIR'])\n"
                "assert Path(os.environ['V2W_PODMAN_ROOT']).parent == root\n"
                "(root / 'compiled-file').touch()\n"
                "Path('scratch-used').write_text(str(root))\n"
                "raise SystemExit(75)\n")
            site = base / 'shard.env'
            values = {'V2W_ROOT': base / 'actor', 'V2W_OUTPUT': base / 'out',
                      'V2W_PYTHON': sys.executable, 'V2W_CONTAINER_BIN': '/bin/false'}
            site.write_text('\n'.join(f'{key}={shlex.quote(str(value))}' for key, value in values.items()))
            result = subprocess.run(['bash', spool, site],
                                    env=dict(os.environ, SLURM_JOB_ID='42', SLURM_TMPDIR=tmp),
                                    capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 75, result.stderr)
            self.assertEqual((base / 'out/_control/submissions/42.exit').read_text(), '75\n')
            self.assertFalse(Path((base / 'actor/scratch-used').read_text()).exists())
            self.assertTrue(sentinel.exists())
