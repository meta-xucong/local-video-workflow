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
import gpu_handoff as handoff


CHILD = '''
from pathlib import Path
import sys
import gpu_coordination as coord
import gpu_handoff as handoff
import gpu_render as render

state, lock, expected_lease = sys.argv[1:]
handoff.STATE_FILE = Path(state)
coord.LOCK_FILE = Path(lock)
coord.comfy_state = lambda: 'idle'
render.require_comfy_safe = coord.comfy_state
render.require_exclusive_gpu = lambda: True
render._ollama_process_present = lambda: False
assert coord.gpu_lock_status() == 'busy'
assert coord.gpu_lock_held_by_current_process() == (expected_lease == 'yes')

def unclear_submission():
    handoff.mark_submission_started()
    raise SystemExit(4)

result, code = render.run_render(unclear_submission, hold_gpu=True, tracks_submission=True)
assert result is None
assert code == (4 if expected_lease == 'yes' else 6), code
'''


class ParentSubmissionTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = directory / 'handoff.json'
        self.lock = directory / 'gpu.lock'
        self.enterContext(patch.object(handoff, 'STATE_FILE', self.state))
        self.enterContext(patch.object(coord, 'LOCK_FILE', self.lock))
        self.enterContext(patch.object(coord, 'TICKET_FILE', directory / 'ticket'))
        self.enterContext(patch.object(coord, 'comfy_state', return_value='idle'))

    def run_child(self, inherit_lease):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
        if not inherit_lease:
            env.pop('LOCAL_VIDEO_GPU_LEASE', None)
        result = subprocess.run(
            [sys.executable, '-c', CHILD, str(self.state), str(self.lock),
             'yes' if inherit_lease else 'no'],
            cwd=SCRIPTS, env=env, capture_output=True, text=True, encoding='utf-8', timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_subprocess_without_inherited_lease_leaves_parent_state_intact(self):
        with coord.gpu_session(), handoff.tracked_handoff('chain', 'comfyui') as tx:
            tx.set('preparing')
            before = self.state.read_bytes()
            self.run_child(inherit_lease=False)
            self.assertEqual(self.state.read_bytes(), before)

    def test_parent_error_preserves_child_uncertainty(self):
        with self.assertRaisesRegex(RuntimeError, 'stage failed'):
            with coord.gpu_session(), handoff.tracked_handoff('chain', 'comfyui'):
                self.run_child(inherit_lease=True)
                self.assertEqual(handoff.read_status()['outcome'], 'submission_unknown')
                raise RuntimeError('stage failed')
        self.assert_unsafe_until_comfy_exits()

    def test_parent_normal_exit_preserves_child_uncertainty(self):
        with self.assertRaises(coord.GpuBusy):
            with coord.gpu_session(), handoff.tracked_handoff('chain', 'comfyui'):
                self.run_child(inherit_lease=True)
                self.assertEqual(handoff.read_status()['outcome'], 'submission_unknown')
        self.assert_unsafe_until_comfy_exits()

    def assert_unsafe_until_comfy_exits(self):
        self.assertEqual(handoff.read_status()['outcome'], 'submission_unknown')
        self.assertEqual(coord.gpu_lock_status(), 'free')
        before = self.state.read_bytes()
        with coord.gpu_session(), self.assertRaises(coord.GpuBusy):
            with handoff.tracked_handoff('console', 'qwen'):
                self.fail('new GPU operation admitted with uncertain submission')
        self.assertEqual(self.state.read_bytes(), before)
        with patch.object(coord, 'comfy_state', return_value='offline'), \
                patch.object(coord, 'other_comfy_processes_present', return_value=False):
            with coord.gpu_session(), handoff.tracked_handoff('console', 'qwen'):
                pass
        self.assertEqual(handoff.read_status()['phase'], 'finished')
