import io
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import gpu_coordination as coord
import gpu_handoff as handoff
import gpu_render as render
import vram_scheduler as scheduler


class HandoffStateTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.state_file = Path(directory) / 'state.json'
        self.enterContext(patch.object(handoff, 'STATE_FILE', self.state_file))

    def test_persisted_state_reports_age_and_staleness(self):
        self.assertEqual(handoff.read_status()['phase'], 'idle')
        with patch.object(handoff.time, 'time', return_value=100):
            with handoff.tracked_handoff(source='renderer', target='comfyui') as tx:
                tx.set('starting')
                with patch.object(handoff.time, 'time', return_value=100 + handoff.STALE_AFTER + 1):
                    status = handoff.read_status()
                    self.assertEqual(status['phase'], 'starting')
                    self.assertEqual(status['source'], 'renderer')
                    self.assertEqual(status['target'], 'comfyui')
                    self.assertEqual(status['age_seconds'], handoff.STALE_AFTER + 1)
                    self.assertTrue(status['stale'])
        with patch.object(handoff.time, 'time', return_value=100):
            status = handoff.read_status()
        self.assertEqual(status['phase'], 'finished')
        self.assertEqual(status['outcome'], 'complete')
        self.assertFalse(status['stale'])

    def test_failed_atomic_replace_preserves_prior_state(self):
        with handoff.tracked_handoff(source='renderer', target='comfyui') as tx:
            tx.set('starting')
            before = self.state_file.read_bytes()

            def failed_replace(source, destination):
                self.assertEqual(Path(destination), self.state_file)
                self.assertEqual(Path(source).parent, self.state_file.parent)
                self.assertEqual(json.loads(Path(source).read_text(encoding='utf-8'))['phase'], 'generating')
                self.assertEqual(self.state_file.read_bytes(), before)
                raise OSError('replace failed')

            with patch.object(handoff.os, 'replace', side_effect=failed_replace):
                with self.assertRaises(OSError):
                    tx.set('generating')
            self.assertEqual(self.state_file.read_bytes(), before)
            self.assertEqual(list(self.state_file.parent.iterdir()), [self.state_file])


class RenderHandoffTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.state_file = directory / 'state.json'
        stack.enter_context(patch.object(handoff, 'STATE_FILE', self.state_file))
        stack.enter_context(patch.object(coord, 'LOCK_FILE', directory / 'gpu.lock'))
        stack.enter_context(patch.object(coord, 'TICKET_FILE', directory / 'gpu.ticket'))
        stack.enter_context(redirect_stdout(io.StringIO()))
        for module, name, value in (
            (render, 'require_comfy_safe', 'offline'),
            (render, 'do_release', True),
            (render, 'start_comfy_exclusive', True),
            (render, 'ollama_clear', True),
            (render, 'stop_comfy_if_idle', True),
            (render, 'do_recall', True),
            (coord, 'comfy_state', 'offline'),
            (coord, 'other_comfy_processes_present', False),
            (coord, 'gpu_free_mib', 27000),
            (scheduler, '_ollama_process_present', False),
            (scheduler, '_ollama_port_free', True),
        ):
            setattr(self, name, stack.enter_context(patch.object(module, name, return_value=value)))
        self.recovery_recall = stack.enter_context(patch.object(scheduler, 'do_recall', return_value=True))
        self.generate = Mock(return_value='artifact')

    def test_admission_rejections_preserve_prior_state(self):
        with handoff.tracked_handoff(source='console', target='qwen4'):
            pass
        before = self.state_file.read_bytes()
        with coord.gpu_session():
            self.assertEqual(render.run_render(self.generate), (None, 6))
        for state in ('busy', 'unknown'):
            with self.subTest(state=state):
                self.require_comfy_safe.return_value = state
                self.assertEqual(render.run_render(self.generate), (None, 6))
        self.require_comfy_safe.return_value = 'offline'
        self.assertEqual(render.run_render(self.generate, require_ready=True), (None, 2))
        self.assertEqual(render.run_render(self.generate, scheduled=False), (None, 6))
        self.assertEqual(self.state_file.read_bytes(), before)
        self.do_release.assert_not_called()
        self.generate.assert_not_called()
        self.recovery_recall.assert_not_called()

    def test_hold_gpu_obeys_parent_lock_and_reuses_active_tracker(self):
        with patch.object(render, '_ollama_process_present', return_value=False), \
                patch.object(render, 'require_exclusive_gpu', return_value=True):
            self.require_comfy_safe.return_value = 'idle'
            self.assertEqual(render.run_render(self.generate, hold_gpu=True), (None, 6))
            with coord.gpu_session(), handoff.tracked_handoff(source='chain', target='comfyui') as tx:
                self.assertEqual(render.run_render(self.generate, hold_gpu=True), ('artifact', 0))
                self.assertEqual(tx.submission_count, 1)
                self.assertTrue(tx.submission_terminal)
                self.assertEqual(handoff.read_status()['source'], 'chain')
        self.generate.assert_called_once_with()
        self.do_release.assert_not_called()
        self.stop_comfy_if_idle.assert_not_called()
        self.do_recall.assert_not_called()

    def test_old_comfy_stop_failure_has_no_recovery_grant(self):
        self.require_comfy_safe.return_value = 'idle'
        self.stop_comfy_if_idle.return_value = False
        self.assertEqual(render.run_render(self.generate), (None, 6))
        self.do_release.assert_not_called()
        self.recovery_recall.assert_not_called()
        self.assertIn('recovery_not_permitted', handoff.read_status()['outcome'])

    def test_release_exception_can_restore_qwen_after_positive_checks(self):
        self.do_release.side_effect = OSError('release interrupted')
        self.assertEqual(render.run_render(self.generate), (None, 6))
        self.start_comfy_exclusive.assert_not_called()
        self.generate.assert_not_called()
        self.recovery_recall.assert_called_once_with(keep='2h')
        status = handoff.read_status()
        self.assertEqual(status['phase'], 'failed')
        self.assertEqual(status['failure'], 'OSError')
        self.assertIn('qwen4_restored', status['outcome'])

    def test_start_failure_can_restore_qwen_after_positive_checks(self):
        self.start_comfy_exclusive.return_value = False
        self.assertEqual(render.run_render(self.generate), (None, 6))
        self.generate.assert_not_called()
        self.recovery_recall.assert_called_once_with(keep='2h')
        self.assertIn('qwen4_restored', handoff.read_status()['outcome'])

    def test_no_rollback_when_any_independent_check_is_inconclusive(self):
        self.start_comfy_exclusive.side_effect = OSError('start interrupted')
        for module, name, value in (
            (coord, 'comfy_state', 'unknown'),
            (coord, 'comfy_state', 'idle'),
            (coord, 'other_comfy_processes_present', None),
            (coord, 'other_comfy_processes_present', True),
        ):
            with self.subTest(probe=name, value=value):
                with patch.object(module, name, return_value=value):
                    self.assertEqual(render.run_render(self.generate), (None, 6))
                status = handoff.read_status()
                self.assertEqual(status['phase'], 'failed')
                self.assertIn('unsafe_state_for_recovery', status['outcome'])
        self.generate.assert_not_called()
        self.stop_comfy_if_idle.assert_not_called()
        self.recovery_recall.assert_not_called()

    def test_generation_exit_cannot_restore_qwen_even_with_a_low_code(self):
        for exit_code, expected in ((0, 1), (1, 1), (2, 2), (4, 4), (91, 91), (None, 1), ('error', 1)):
            with self.subTest(exit_code=exit_code):
                self.generate.side_effect = SystemExit(exit_code)
                self.assertEqual(render.run_render(self.generate), (None, expected))
                status = handoff.read_status()
                self.assertEqual(status['phase'], 'failed')
                self.assertEqual(status['failure'], str(exit_code))
                self.assertEqual(status['outcome'], 'submission_unknown')
        self.stop_comfy_if_idle.assert_not_called()
        self.do_recall.assert_not_called()
        self.recovery_recall.assert_not_called()

    def test_known_pre_submit_exit_can_restore_qwen(self):
        for exit_code, expected in ((0, 1), (1, 1), (2, 2), (6, 6), (91, 91)):
            with self.subTest(exit_code=exit_code):
                self.generate.side_effect = SystemExit(exit_code)
                self.recovery_recall.reset_mock()
                self.assertEqual(render.run_render(self.generate, tracks_submission=True), (None, expected))
                self.recovery_recall.assert_called_once_with(keep='2h')
                status = handoff.read_status()
                self.assertEqual(status['phase'], 'failed')
                self.assertEqual(status['failure'], str(exit_code))
                self.assertIn('qwen4_restored', status['outcome'])

    def test_explicitly_tracked_uncertain_exit_preserves_comfy(self):
        for exit_code, expected in ((1, 1), (4, 4), (91, 91), ('error', 1)):
            with self.subTest(exit_code=exit_code):
                def generate():
                    handoff.mark_submission_started()
                    raise SystemExit(exit_code)

                self.assertEqual(render.run_render(generate, tracks_submission=True), (None, expected))
                status = handoff.read_status()
                self.assertEqual(status['phase'], 'failed')
                self.assertEqual(status['outcome'], 'submission_unknown')
        self.stop_comfy_if_idle.assert_not_called()
        self.do_recall.assert_not_called()
        self.recovery_recall.assert_not_called()

    def test_prior_ambiguous_submission_blocks_new_handoff_while_comfy_is_online(self):
        self.generate.side_effect = SystemExit(4)
        self.assertEqual(render.run_render(self.generate), (None, 4))
        before = self.state_file.read_bytes()
        self.comfy_state.return_value = 'idle'
        self.require_comfy_safe.return_value = 'idle'
        self.assertEqual(render.run_render(self.generate), (None, 6))
        self.assertEqual(self.state_file.read_bytes(), before)
        self.generate.assert_called_once_with()
        self.do_release.assert_called_once_with()
        self.stop_comfy_if_idle.assert_not_called()
        self.recovery_recall.assert_not_called()

    def test_explicitly_tracked_completion_requires_terminal_marker(self):
        def unverified_generate():
            handoff.mark_submission_started()
            return 'artifact'

        self.assertEqual(render.run_render(unverified_generate, tracks_submission=True), (None, 6))
        self.stop_comfy_if_idle.assert_not_called()
        self.do_recall.assert_not_called()
        self.recovery_recall.assert_not_called()
        self.assertEqual(handoff.read_status()['phase'], 'failed')

    def test_verified_terminal_scheduler_failure_preserves_exit_code_and_failed_state(self):
        self.comfy_state.side_effect = ['idle', 'offline']

        def generate():
            handoff.mark_submission_started()
            handoff.mark_submission_terminal()
            raise scheduler.SchedulerError('workflow failed', code=1)

        with patch.object(coord, 'stop_comfy_if_idle', return_value=True) as stop:
            self.assertEqual(render.run_render(generate, tracks_submission=True), (None, 1))
        stop.assert_called_once_with()
        self.recovery_recall.assert_called_once_with(keep='2h')
        status = handoff.read_status()
        self.assertEqual(status['phase'], 'failed')
        self.assertEqual(status['failure'], '1')
        self.assertIn('qwen4_restored', status['outcome'])

    def test_terminal_failure_does_not_recover_when_comfy_is_busy(self):
        self.comfy_state.return_value = 'busy'

        def generate():
            handoff.mark_submission_started()
            handoff.mark_submission_terminal()
            raise SystemExit(1)

        self.assertEqual(render.run_render(generate, tracks_submission=True), (None, 1))
        self.recovery_recall.assert_not_called()
        self.assertIn('unsafe_state_for_recovery', handoff.read_status()['outcome'])

    def test_ambiguous_generation_exception_preserves_comfy(self):
        self.generate.side_effect = TimeoutError('submit response missing')
        self.assertEqual(render.run_render(self.generate), (None, 6))
        self.stop_comfy_if_idle.assert_not_called()
        self.do_recall.assert_not_called()
        self.recovery_recall.assert_not_called()
        status = handoff.read_status()
        self.assertEqual(status['phase'], 'failed')
        self.assertEqual(status['failure'], 'TimeoutError')
        self.assertEqual(status['outcome'], 'submission_unknown')

    def test_success_tracks_release_start_generation_and_recall_in_order(self):
        events = []

        def observe(name, result=True):
            def call():
                events.append((name, handoff.read_status()['phase']))
                return result
            return call

        self.do_release.side_effect = observe('release')
        self.start_comfy_exclusive.side_effect = observe('start')
        self.generate.side_effect = observe('generate', 'artifact')
        self.stop_comfy_if_idle.side_effect = observe('stop')
        self.do_recall.side_effect = observe('recall')
        self.assertEqual(render.run_render(self.generate), ('artifact', 0))
        self.assertEqual(events, [('release', 'releasing'), ('start', 'starting'),
                                  ('generate', 'generating'), ('stop', 'recalling'),
                                  ('recall', 'recalling')])
        self.assertEqual(handoff.read_status()['phase'], 'finished')
        self.recovery_recall.assert_not_called()

    def test_explicitly_tracked_success_recalls_in_normal_cleanup(self):
        def generate():
            handoff.mark_submission_started()
            handoff.mark_submission_terminal()
            return 'artifact'

        self.assertEqual(render.run_render(generate, tracks_submission=True), ('artifact', 0))
        self.stop_comfy_if_idle.assert_called_once_with()
        self.do_recall.assert_called_once_with()
        self.recovery_recall.assert_not_called()
        self.assertEqual(handoff.read_status()['phase'], 'finished')

    def test_failed_normal_recall_is_not_retried(self):
        self.do_recall.return_value = False
        self.assertEqual(render.run_render(self.generate), (None, 6))
        self.do_recall.assert_called_once_with()
        self.recovery_recall.assert_not_called()
        self.assertEqual(handoff.read_status()['phase'], 'failed')

    def test_successful_generation_requires_verified_stop_before_recall(self):
        self.stop_comfy_if_idle.return_value = False
        self.assertEqual(render.run_render(self.generate), (None, 6))
        self.do_recall.assert_not_called()
        self.recovery_recall.assert_not_called()
        self.assertEqual(handoff.read_status()['phase'], 'failed')
