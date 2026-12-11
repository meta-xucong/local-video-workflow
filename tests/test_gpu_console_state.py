import json
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import gpu_coordination as coord
import gpu_handoff
import gpu_switch_console as console
import vram_scheduler as scheduler


def request(method, path):
    handler = object.__new__(console.Handler)
    handler.path = path
    handler._send = Mock()
    getattr(handler, f'do_{method}')()
    code, body = handler._send.call_args.args[:2]
    return code, body


class ConsoleStatusTests(unittest.TestCase):
    def test_status_distinguishes_idle_active_failed_unknown(self):
        cases = (
            ('idle', 'free', 'idle'), ('finished', 'free', 'idle'),
            ('idle', 'busy', 'active'), ('finished', 'busy', 'active'),
            ('releasing', 'busy', 'active'), ('starting', 'busy', 'active'),
            ('generating', 'busy', 'active'), ('between_stages', 'busy', 'active'),
            ('recalling', 'busy', 'active'), ('generating', 'free', 'failed'),
            ('failed', 'free', 'failed'), ('failed', 'busy', 'failed'),
            ('generating', 'unknown', 'unknown'), ('unknown', 'free', 'unknown'),
        )
        for phase, lock, expected in cases:
            with self.subTest(phase=phase, lock=lock), ExitStack() as stack:
                record = dict(phase=phase, target='h3', source='scheduler', failure='release_failed',
                              outcome='qwen4_restored', updated_at='2026-12-11T12:00:00+00:00',
                              age_seconds=60, stale=True, prompt_id=None)
                stack.enter_context(patch.object(console, 'read_status', return_value=record))
                stack.enter_context(patch.object(console, 'gpu_lock_status', return_value=lock))
                forbidden = ('gpu_session', 'tracked_handoff', 'get_status', 'do_release',
                             'stop_comfy_if_idle', 'start_comfy_exclusive', 'do_recall')
                actions = [stack.enter_context(patch.object(console, name)) for name in forbidden]
                code, body = request('GET', '/api/status')
                self.assertEqual(code, 200)
                payload = json.loads(body)
                self.assertEqual(payload['handoff'], record)
                self.assertEqual(payload['gpu_lock'], lock)
                self.assertEqual(payload['handoff_state'], expected)
                for action in actions:
                    action.assert_not_called()

    def test_completion_during_status_sampling_is_not_reported_as_interrupted(self):
        with patch.object(console, 'read_status', side_effect=[{'phase': 'recalling'}, {'phase': 'finished'}]), \
                patch.object(console, 'gpu_lock_status', return_value='free'):
            status = console.status_json()
        self.assertEqual(status['handoff']['phase'], 'finished')
        self.assertEqual(status['handoff_state'], 'idle')

    def test_switch_gate_uses_live_lock_snapshot_and_not_age_of_closed_record(self):
        ready = dict(console.empty_status(), switching=False, gpu_lock='free', stale=False,
                     ollama=True, ollama_models=['qwen4-uncensored:latest'], comfy_state='offline',
                     handoff={'phase': 'finished', 'stale': True})
        for overrides, expected in (
            ({}, None),
            ({'handoff': {'phase': 'generating'}}, 'submission_unknown'),
            ({'handoff': {'phase': 'failed', 'outcome': 'submission_unknown'}}, 'submission_unknown'),
            ({'handoff': {'phase': 'unknown'}}, 'handoff_unknown'),
            ({'gpu_lock': 'busy'}, 'gpu_busy'),
            ({'gpu_lock': 'unknown'}, 'gpu_lock_unknown'),
            ({'switching': True}, 'switching'),
            ({'stale': True}, 'status_stale'),
            ({'comfy_state': 'busy'}, 'comfy_busy'),
            ({'comfy_state': 'unknown'}, 'comfy_unknown'),
            ({'ollama_models': None}, 'ollama_models_unknown'),
            ({'ollama_models': None, 'ollama': False}, None),
        ):
            with self.subTest(overrides=overrides):
                self.assertEqual(console.switch_block_reason({**ready, **overrides}), expected)

    def test_unknown_model_residency_warns_if_version_probe_succeeds(self):
        with patch.object(console, 'ollama_loaded_models', side_effect=scheduler.SchedulerError('timeout')), \
                patch.object(console, 'ollama_version_ok', return_value=True), \
                patch.object(console, 'comfy_snapshot', return_value=('busy', {'running': 1, 'pending': 0})), \
                patch.object(console, 'comfy_history', return_value=None), \
                patch.object(console, 'gpu_memory_mib', return_value=(None, None, None)):
            status = console.get_status()
        self.assertTrue(status['ollama'])
        self.assertIsNone(status['qwen_loaded'])
        self.assertEqual(status['mode'], 'unknown')
        self.assertEqual(status['guard']['code'], 'ollama_models_unknown')

    def test_console_has_one_comfy_service_button(self):
        code, page = request('GET', '/')
        self.assertEqual(code, 200)
        self.assertEqual(page.count('<button'), 2)
        self.assertIn('仅启动 ComfyUI 服务</button>', page)
        self.assertNotIn('btn-img', page)


class ConsoleSwitchTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(gpu_handoff, 'STATE_FILE', Path(directory) / 'handoff.json'))
        self.stack.enter_context(patch.object(coord, 'TICKET_FILE', Path(directory) / 'ticket'))
        self.stack.enter_context(patch.object(console, 'invalidate_status'))
        self.stack.enter_context(patch.object(console, 'log'))
        self.stack.enter_context(patch.object(console, 'gpu_session', self.fake_gpu_session))
        self.stack.enter_context(patch.object(console, 'gpu_lock_status',
                                               side_effect=lambda: 'busy' if self.in_session else 'free'))
        self.in_session = False
        self.events = []

    @contextmanager
    def fake_gpu_session(self):
        self.in_session = True
        self.events.append('lock')
        try:
            yield
        finally:
            self.events.append('unlock')
            self.in_session = False

    def observe(self, name, phase, target, result=True):
        def action(*args, **kwargs):
            self.assertTrue(self.in_session)
            status = gpu_handoff.read_status()
            self.assertEqual((status['phase'], status['source'], status['target']), (phase, 'console', target))
            self.events.append(name)
            return result
        return action

    def post(self, target):
        code, body = request('POST', f'/api/switch/{target}')
        return code, json.loads(body)

    def test_both_comfy_routes_track_the_same_service_only_switch(self):
        for route in ('comfyui', 'qwenimage'):
            with self.subTest(route=route), \
                    patch.object(console, 'comfy_state', return_value='offline'), \
                    patch.object(console, 'other_comfy_processes_present', return_value=False), \
                    patch.object(console, 'do_release', side_effect=self.observe('release', 'releasing', 'comfyui')), \
                    patch.object(console, 'start_comfy_exclusive',
                                 side_effect=self.observe('start', 'starting', 'comfyui')) as start:
                self.events.clear()
                code, payload = self.post(route)
                self.assertEqual(code, 200)
                self.assertTrue(payload['ok'])
                self.assertEqual(payload['status']['handoff']['phase'], 'finished')
                self.assertEqual(self.events, ['lock', 'release', 'start', 'unlock'])
                start.assert_called_once_with(issue_ticket=False)

    def test_comfy_pre_submission_failure_recovers_while_locked(self):
        with patch.object(console, 'comfy_state', return_value='offline'), \
                patch.object(console, 'other_comfy_processes_present', return_value=False), \
                patch.object(console, 'do_release', side_effect=self.observe('release', 'releasing', 'comfyui')), \
                patch.object(console, 'start_comfy_exclusive',
                             side_effect=self.observe('start', 'starting', 'comfyui', False)), \
                patch.object(coord, 'comfy_state', return_value='offline'), \
                patch.object(coord, 'other_comfy_processes_present', return_value=False), \
                patch.object(coord, 'gpu_free_mib', return_value=28000), \
                patch.object(scheduler, '_ollama_process_present', return_value=False), \
                patch.object(scheduler, '_ollama_port_free', return_value=True), \
                patch.object(scheduler, 'do_recall',
                             side_effect=self.observe('recover', 'recalling', 'comfyui')):
            code, payload = self.post('comfyui')
        self.assertEqual(code, 502)
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['code'], 'comfy_start_failed')
        self.assertEqual(payload['status']['handoff']['outcome'], 'qwen4_restored')
        self.assertEqual(payload['status']['handoff_state'], 'failed')
        self.assertEqual(self.events, ['lock', 'release', 'start', 'recover', 'unlock'])

    def test_comfy_busy_does_not_release_or_grant_recovery(self):
        with patch.object(console, 'comfy_state', return_value='busy'), \
                patch.object(console, 'do_release') as release, \
                patch.object(scheduler, 'do_recall') as recovery:
            code, payload = self.post('comfyui')
        self.assertEqual(code, 409)
        self.assertEqual(payload['code'], 'comfy_busy')
        self.assertEqual(payload['status']['handoff']['outcome'], 'recovery_not_permitted')
        release.assert_not_called()
        recovery.assert_not_called()

    def test_manual_qwen_recall_failure_is_tracked_without_retry(self):
        with patch.object(console, 'comfy_state', return_value='offline'), \
                patch.object(console, 'other_comfy_processes_present', return_value=False), \
                patch.object(console, 'do_recall',
                             side_effect=self.observe('recall', 'recalling', 'qwen', False)), \
                patch.object(scheduler, 'do_recall') as recovery:
            code, payload = self.post('qwen')
        self.assertEqual(code, 502)
        self.assertEqual(payload['code'], 'ollama_load_failed')
        self.assertEqual(payload['status']['handoff']['outcome'], 'recovery_not_permitted')
        self.assertEqual(self.events, ['lock', 'recall', 'unlock'])
        recovery.assert_not_called()

    def test_comfy_release_failure_includes_scheduler_reason_and_does_not_start(self):
        def refuse(*, on_error):
            on_error('[release] 无法确认 Ollama 监听进程归属')
            return False

        with patch.object(console, 'comfy_state', return_value='offline'), \
                patch.object(console, 'other_comfy_processes_present', return_value=False), \
                patch.object(console, 'do_release', side_effect=refuse), \
                patch.object(console, 'start_comfy_exclusive') as start, \
                patch.object(gpu_handoff, '_recover', return_value='unsafe_state_for_recovery'):
            code, payload = self.post('comfyui')
        self.assertEqual(code, 502)
        self.assertEqual(payload['code'], 'ollama_release_failed')
        self.assertIn('监听进程归属', payload['error'])
        self.assertTrue(any('监听进程归属' in args.args[1] for args in console.log.call_args_list))
        start.assert_not_called()

    def test_manual_qwen_delegates_residency_and_ttl_to_scheduler(self):
        with patch.object(console, 'comfy_state', return_value='offline'), \
                patch.object(console, 'other_comfy_processes_present', return_value=False), \
                patch.object(console, 'do_recall', side_effect=self.observe('recall', 'recalling', 'qwen')) as recall:
            code, payload = self.post('qwen')
        self.assertEqual(code, 200)
        self.assertTrue(payload['ok'])
        self.assertEqual(recall.call_args.kwargs['keep'], '2h')

    def test_unreadable_handoff_is_not_reported_as_gpu_lock_contention(self):
        gpu_handoff.STATE_FILE.write_text('{ invalid json', encoding='utf-8')
        with patch.object(console, 'switch_to_qwen') as switch:
            code, payload = self.post('qwen')
        self.assertEqual(code, 503)
        self.assertEqual(payload['code'], 'handoff_unknown')
        self.assertEqual(payload['status']['gpu_lock'], 'free')
        switch.assert_not_called()

    def test_unknown_submission_response_points_to_reconciliation(self):
        prompt_id = 'fc7ed3ae-af82-4b53-872c-8fd45e2fb0a3'
        record = {'phase': 'failed', 'outcome': 'submission_unknown', 'prompt_id': prompt_id}
        with patch.object(console, 'tracked_handoff', side_effect=console.GpuBusy('提交未确认')), \
                patch.object(console, 'read_status', return_value=record), \
                patch.object(console, 'switch_to_qwen') as switch:
            code, payload = self.post('qwen')
        self.assertEqual(code, 409)
        self.assertEqual(payload['code'], 'submission_unknown')
        self.assertIn(f'vram_scheduler.py reconcile --prompt-id {prompt_id}', payload['error'])
        self.assertEqual(payload['status']['handoff']['prompt_id'], prompt_id)
        self.assertEqual(payload['status']['switch_block_reason'], 'submission_unknown')
        switch.assert_not_called()

    def test_gpu_session_refusal_does_not_record_a_transaction(self):
        with patch.object(console, 'gpu_session', side_effect=console.GpuBusy), \
                patch.object(console, 'gpu_lock_status', return_value='busy'), \
                patch.object(console, 'tracked_handoff') as tracked:
            code, payload = self.post('qwen')
        self.assertEqual(code, 409)
        self.assertEqual(payload['status']['gpu_lock'], 'busy')
        self.assertEqual(payload['status']['handoff_state'], 'active')
        tracked.assert_not_called()
