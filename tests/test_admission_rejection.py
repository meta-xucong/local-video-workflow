"""Offline tests: no services, models or media submissions."""
import io
import json
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import gpu_coordination as coord
import gpu_handoff as handoff
import qwen_img_run as runner

DETAIL = {'error': {'type': 'prompt_outputs_failed_validation', 'message': 'bad node'},
          'node_errors': {'4': {'errors': [{'type': 'return_type_mismatch'}]}}}


class RejectionTests(unittest.TestCase):
    def test_classifier_is_conservative(self):
        self.assertTrue(handoff.confirmed_admission_rejection(400, DETAIL))
        for status, detail in [(422, DETAIL), (500, DETAIL), (400, {}),
                               (400, dict(DETAIL, prompt_id='unexpected')),
                               (400, dict(DETAIL, number=0)),
                               (400, dict(DETAIL, error={'type': 'other', 'message': 'bad'})),
                               (400, dict(DETAIL, node_errors=[]))]:
            self.assertFalse(handoff.confirmed_admission_rejection(status, detail))

    def test_runner_acknowledges_only_complete_validation_rejection(self):
        for status, body, terminal in [
            (400, json.dumps(DETAIL).encode(), True),
            (500, json.dumps(DETAIL).encode(), False),
            (422, json.dumps(DETAIL).encode(), False),
            (400, b'not json', False),
            (400, b'x' * (1024 * 1024 + 1), False),
        ]:
            with self.subTest(status=status, terminal=terminal), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                ticket = root / 'ticket'
                ticket.write_text('test')
                args = Namespace(prompt='A blue cube', width=512, height=512,
                                 steps=1, cfg=1, unet=None)
                error = HTTPError(coord.COMFY_URL + '/prompt', status, 'rejected',
                                  None, io.BytesIO(body))
                with patch.object(handoff, 'STATE_FILE', root / 'state.json'), \
                     patch.object(coord, 'LOCK_FILE', root / 'lock'), \
                     patch.object(runner, 'TICKET_FILE', ticket), \
                     patch.object(runner, 'check_submit'), \
                     patch.object(runner, 'open_api', side_effect=error) as post, \
                     patch.object(handoff, '_recover', return_value='qwen4_restored') as recover:
                    with self.assertRaises(SystemExit), coord.gpu_session():
                        with handoff.tracked_handoff('test', 'comfyui') as tx:
                            tx.allow_recovery()
                            runner.generate(args, {})
                    post.assert_called_once()
                    self.assertEqual(tx.submission_terminal, terminal)
                    self.assertEqual(recover.call_count, int(terminal))
                    self.assertEqual(handoff.read_status()['outcome'],
                                     'qwen4_restored' if terminal else 'submission_unknown')


if __name__ == '__main__':
    unittest.main()
