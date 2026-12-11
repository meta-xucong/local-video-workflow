import io
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import gpu_chain as chain
import gpu_coordination as coord
import gpu_handoff as handoff
import gpu_render as render
import vram_scheduler as scheduler


class ChainTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        stack.enter_context(redirect_stdout(io.StringIO()))
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.state_file = directory / 'state.json'
        stack.enter_context(patch.object(handoff, 'STATE_FILE', self.state_file))
        stack.enter_context(patch.object(coord, 'LOCK_FILE', directory / 'gpu.lock'))
        stack.enter_context(patch.object(coord, 'TICKET_FILE', directory / 'gpu.ticket'))
        self.comfy = 'offline'
        self.events = []

        def observe(name, state=None):
            self.events.append((name, handoff.read_status()['phase']))
            if state is not None:
                self.comfy = state
            return True

        for module, name, kwargs in (
            (chain, 'require_comfy_safe', {'side_effect': lambda: self.comfy}),
            (coord, 'comfy_state', {'side_effect': lambda: self.comfy}),
            (render, 'require_comfy_safe', {'side_effect': lambda: self.comfy}),
            (chain, 'other_comfy_processes_present', {'return_value': False}),
            (coord, 'other_comfy_processes_present', {'return_value': False}),
            (chain, 'gpu_free_mib', {'return_value': 27000}),
            (coord, 'gpu_free_mib', {'return_value': 27000}),
            (render, 'require_exclusive_gpu', {'return_value': True}),
            (render, '_ollama_process_present', {'return_value': False}),
            (chain, '_ollama_process_present', {'return_value': False}),
            (scheduler, '_ollama_process_present', {'return_value': False}),
            (chain, '_ollama_port_free', {'return_value': True}),
            (scheduler, '_ollama_port_free', {'return_value': True}),
            (chain, 'do_release', {'side_effect': lambda: observe('release')}),
            (chain, 'start_comfy_exclusive', {'side_effect': lambda: observe('start', 'idle')}),
            (chain, 'stop_comfy_if_idle', {'side_effect': lambda: observe('stop', 'offline')}),
            (chain, 'do_recall', {'side_effect': lambda: observe('recall')}),
        ):
            stack.enter_context(patch.object(module, name, **kwargs))
        self.recovery_recall = stack.enter_context(patch.object(scheduler, 'do_recall', return_value=True))

    def test_admission_busy_does_not_mutate_gpu_or_state(self):
        self.comfy = 'busy'
        with self.assertRaises(scheduler.SchedulerError):
            with chain.chain_session():
                self.fail('busy chain was admitted')
        self.assertFalse(self.state_file.exists())
        self.assertEqual(self.events, [])

    def test_failed_release_allows_verified_pre_submit_recovery(self):
        with patch.object(chain, 'do_release', return_value=False):
            with self.assertRaises(scheduler.SchedulerError):
                with chain.chain_session():
                    self.fail('failed release admitted chain body')
        self.assertEqual(handoff.read_status()['outcome'], 'qwen4_restored')
        self.recovery_recall.assert_called_once_with(keep='2h')
        self.assertEqual(self.events, [])

    def test_manual_stage_helpers_refuse_persisted_unresolved_submission(self):
        self.comfy = 'idle'
        with coord.gpu_session():
            with self.assertRaises(SystemExit):
                with handoff.tracked_handoff(source='renderer-stage', target='comfyui') as tx:
                    tx.mark_submission_started()
                    raise SystemExit(4)
            before = self.state_file.read_bytes()
            for stage in (chain.start_stage, chain.finish_stage):
                with self.subTest(stage=stage.__name__), self.assertRaises(coord.GpuBusy):
                    stage()
            self.assertEqual(self.state_file.read_bytes(), before)
        self.assertEqual(self.events, [])

    def test_body_exception_leaves_chain_and_ambiguous_post_intact(self):
        with self.assertRaisesRegex(RuntimeError, 'lost response'):
            with chain.chain_session():
                chain.start_stage()
                handoff.mark_submission_started()
                raise RuntimeError('lost response')
        self.assertEqual(handoff.read_status()['outcome'], 'submission_unknown')
        self.assertEqual(self.events, [('release', 'releasing'), ('release', 'releasing'),
                                       ('start', 'starting')])
        self.recovery_recall.assert_not_called()

    def test_swallowed_ambiguous_post_refuses_normal_chain_cleanup(self):
        with self.assertRaises(coord.GpuBusy):
            with chain.chain_session():
                chain.start_stage()
                handoff.mark_submission_started()
        self.assertEqual(handoff.read_status()['outcome'], 'submission_unknown')
        self.assertTrue(all(event not in ('stop', 'recall') for event, _ in self.events))
        self.recovery_recall.assert_not_called()

    def test_verified_stages_reuse_tracker_and_recall_after_teardown(self):
        def generate():
            handoff.mark_submission_started()
            self.assertEqual(handoff.read_status()['phase'], 'generating')
            handoff.mark_submission_terminal()
            return 'artifact'

        with chain.chain_session():
            for _ in range(2):
                chain.start_stage()
                self.assertEqual(render.run_render(generate, hold_gpu=True, tracks_submission=True),
                                 ('artifact', 0))
                chain.finish_stage()
        self.assertEqual(handoff.read_status()['phase'], 'finished')
        self.assertEqual([event for event, _ in self.events],
                         ['release', 'release', 'start', 'stop', 'release', 'start', 'stop', 'recall'])
        self.assertEqual(self.events[-1], ('recall', 'recalling'))
        self.recovery_recall.assert_not_called()

    def test_hold_gpu_without_active_tracker_persists_ambiguous_post(self):
        def generate():
            handoff.mark_submission_started()
            raise SystemExit(4)

        with coord.gpu_session():
            chain.start_stage()
            self.assertEqual(render.run_render(generate, hold_gpu=True, tracks_submission=True), (None, 4))
            status = handoff.read_status()
            self.assertEqual(status['source'], 'renderer-stage')
            self.assertEqual(status['outcome'], 'submission_unknown')
            with self.assertRaises(coord.GpuBusy):
                chain.finish_stage()
        self.assertEqual([event for event, _ in self.events], ['release', 'start'])
