import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import gpu_coordination as coord


class SubmissionFenceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.lock = root / 'gpu.lock'
        self.enterContext(patch.object(coord, 'LOCK_FILE', self.lock))

    def test_stale_lease_does_not_match_new_session(self):
        with coord.gpu_session():
            old = os.environ['LOCAL_VIDEO_GPU_LEASE']
        with coord.gpu_session(), patch.dict(os.environ, LOCAL_VIDEO_GPU_LEASE=old):
            with self.assertRaises(coord.GpuBusy), coord.gpu_submission_fence():
                self.fail('an expired lease was admitted')

    def test_child_keeps_admission_after_parent_is_killed(self):
        program = '''
import subprocess
import sys
from pathlib import Path
import gpu_coordination as coord
coord.LOCK_FILE = Path(sys.argv[1])
child = r"""
import sys
from pathlib import Path
import gpu_coordination as coord
coord.LOCK_FILE = Path(sys.argv[1])
with coord.gpu_submission_fence(), coord.gpu_submission_fence():
    assert coord.gpu_lock_held_by_current_process()
    print('ready', flush=True)
    assert input() == 'finish'
    assert coord.gpu_lock_held_by_current_process()
print('done', flush=True)
"""
with coord.gpu_session():
    subprocess.run([sys.executable, '-B', '-c', child, sys.argv[1]], check=True)
'''
        with subprocess.Popen([sys._base_executable, '-B', '-c', program, str(self.lock)],
                              cwd=SCRIPTS, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True) as parent:
            try:
                self.assertEqual(parent.stdout.readline().strip(), 'ready')
                parent.terminate()
                parent.wait(timeout=5)
                self.assertEqual(coord._lock_status(self.lock), 'free')
                self.assertEqual(coord.gpu_lock_status(), 'busy')
                with self.assertRaises(coord.GpuBusy), coord.gpu_session():
                    self.fail('a new session interleaved with the orphan operation')
                parent.stdin.write('finish\n')
                parent.stdin.flush()
                self.assertEqual(parent.stdout.readline().strip(), 'done')
                with coord.gpu_session():
                    self.assertTrue(coord.gpu_lock_held_by_current_process())
            finally:
                if parent.poll() is None:
                    parent.kill()
