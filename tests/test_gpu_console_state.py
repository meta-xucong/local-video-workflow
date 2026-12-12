import io
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import gpu_coordination as coord
import gpu_handoff
import gpu_switch_console as console
import h3_run
import vram_scheduler as scheduler


def make_handler(path, *, body=b'', origin=None):
    handler = object.__new__(console.Handler)
    handler.path = path
    handler.headers = Message()
    if origin is not None:
        handler.headers['Origin'] = origin
    handler.headers['Content-Type'] = 'application/json'
    handler.headers['Content-Length'] = str(len(body))
    handler.rfile = io.BytesIO(body)
    handler.connection = Mock()
    handler._send = Mock()
    return handler


def request(method, path):
    handler = make_handler(path)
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

    def test_console_exposes_separate_model_buttons(self):
        code, page = request('GET', '/')
        self.assertEqual(code, 200)
        self.assertEqual(page.count('<button'), 3)
        for target, label in (('qwen', 'Qwen4'), ('comfyui', 'MiniMax H3'), ('qwenimage', 'Qwen-Image 2.1')):
            with self.subTest(target=target):
                self.assertIn(f'切到 {label}</button>', page)
                self.assertIn(f"doSwitch('{target}', '切到 {label}')", page)


class ConsoleSwitchTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(gpu_handoff, 'STATE_FILE', Path(directory) / 'handoff.json'))
        self.stack.enter_context(patch.object(coord, 'TICKET_FILE', Path(directory) / 'ticket'))
        self.stack.enter_context(patch.object(console, 'invalidate_status'))
        self.stack.enter_context(patch.object(console, 'log'))
        self.stack.enter_context(patch.object(console, '_manual_session', None))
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

    def test_comfy_routes_warm_the_selected_model_while_locked(self):
        workers = ((45, 1000),)
        for route, target in (('comfyui', 'h3'), ('qwenimage', 'qwenimage')):
            prompt = {target: 'warmup'}
            with self.subTest(route=route), ExitStack() as stack:
                for name, value in (('comfy_state', 'offline'), ('other_comfy_processes_present', False),
                                    ('managed_workers', workers)):
                    stack.enter_context(patch.object(console, name, return_value=value))
                release = self.observe('release', 'releasing', target)
                stack.enter_context(patch.object(console, 'do_release', side_effect=release))
                start = stack.enter_context(patch.object(console, 'start_comfy_exclusive',
                    side_effect=self.observe('start', 'starting', target)))
                warmup = stack.enter_context(patch.object(console, 'warmup_prompt',
                    side_effect=self.observe('build', 'preparing', target, prompt)))
                submit = stack.enter_context(patch.object(console, '_submit',
                    side_effect=self.observe('submit', 'preparing', target, {'prompt_id': 'warmup-id'})))
                wait = stack.enter_context(patch.object(console, '_wait_prompt',
                    side_effect=self.observe('wait', 'preparing', target)))
                recover = stack.enter_context(patch.object(gpu_handoff, '_recover'))
                self.events.clear()

                code, payload = self.post(route)

                self.assertEqual(code, 200, payload)
                self.assertTrue(payload['ok'])
                self.assertEqual(payload['status']['handoff']['phase'], 'finished')
                self.assertEqual(payload['status']['handoff']['target'], target)
                self.assertEqual(self.events, ['lock', 'release', 'start', 'build', 'submit', 'wait', 'unlock'])
                self.assertEqual(console._manual_session, (target, workers))
                start.assert_called_once_with(issue_ticket=False)
                warmup.assert_called_once_with(target)
                submit.assert_called_once_with(prompt, fresh_ticket=True, minimum_free_mib=0)
                wait.assert_called_once_with('warmup-id', timeout=900)
                recover.assert_not_called()

    def test_changed_comfy_workers_invalidate_manual_admission_after_warmup(self):
        console._manual_session = ('qwenimage', ((40, 900),))
        with patch.object(console, 'comfy_state', return_value='offline'), \
                patch.object(console, 'other_comfy_processes_present', return_value=False), \
                patch.object(console, 'do_release', return_value=True), \
                patch.object(console, 'start_comfy_exclusive', return_value=True), \
                patch.object(console, 'managed_workers', side_effect=[((45, 1000),), ((45, 1001),)]), \
                patch.object(console, 'warmup_prompt'), \
                patch.object(console, '_submit', return_value={'prompt_id': 'warmup-id'}), \
                patch.object(console, '_wait_prompt'), \
                patch.object(gpu_handoff, '_recover', return_value='unsafe_state_for_recovery'):
            code, payload = self.post('comfyui')
        self.assertEqual(code, 502)
        self.assertEqual(payload['code'], 'comfy_identity_unknown')
        self.assertIsNone(console._manual_session)

    def test_comfy_pre_submission_failure_recovers_while_locked(self):
        with patch.object(console, 'comfy_state', return_value='offline'), \
                patch.object(console, 'other_comfy_processes_present', return_value=False), \
                patch.object(console, 'do_release', side_effect=self.observe('release', 'releasing', 'h3')), \
                patch.object(console, 'start_comfy_exclusive',
                             side_effect=self.observe('start', 'starting', 'h3', False)), \
                patch.object(coord, 'comfy_state', return_value='offline'), \
                patch.object(coord, 'other_comfy_processes_present', return_value=False), \
                patch.object(coord, 'gpu_free_mib', return_value=28000), \
                patch.object(scheduler, '_ollama_process_present', return_value=False), \
                patch.object(scheduler, '_ollama_port_free', return_value=True), \
                patch.object(scheduler, 'do_recall',
                             side_effect=self.observe('recover', 'recalling', 'h3')):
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


class WarmupPromptTests(unittest.TestCase):
    def test_h3_reconnects_base_loaders_and_keeps_video_output(self):
        workflow = json.loads(Path(h3_run.WF_PATH).read_text(encoding='utf-8'))
        converted = {
            '5': {'inputs': {'clip': ['16', 1], 'vae': ['3', 0]}},
            '8': {'inputs': {'model': ['16', 0], 'steps': 20}},
            '15': {'class_type': 'SaveVideo', 'inputs': {'video': ['14', 0], 'filename_prefix': 'result'}},
            '16': {'inputs': {}},
        }
        schema = {'MiniMaxH3ImageToVideo': {}}
        with patch.object(h3_run, 'get', return_value=schema) as get, \
                patch.object(h3_run, 'ui_to_api', return_value=converted) as convert:
            prompt = console.warmup_prompt('h3')
        get.assert_called_once_with(console.COMFY_URL + '/object_info', timeout=30)
        convert.assert_called_once_with(workflow, schema)
        self.assertEqual(prompt['5']['inputs'], {
            'clip': ['2', 0], 'vae': ['3', 0], 'prompt': 'A still view of a quiet lake.',
            'width': 256, 'height': 256, 'length': 5,
        })
        self.assertEqual(prompt['8']['inputs'], {'model': ['1', 0], 'steps': 1})
        self.assertNotIn('16', prompt)
        self.assertEqual(prompt['15'], {'class_type': 'SaveVideo', 'inputs': {
            'video': ['14', 0], 'filename_prefix': 'DSH_H3_Warmup/preview',
        }})

    def test_qwen_image_uses_small_latent_and_decoded_preview(self):
        with patch.object(h3_run, 'get', return_value={'PreviewImage': {}}), \
                patch.object(h3_run, 'ui_to_api') as convert:
            prompt = console.warmup_prompt('qwenimage')
        convert.assert_not_called()
        for node_id in ('4', '12'):
            inputs = prompt[node_id]['inputs']
            self.assertEqual((inputs['width'], inputs['height']), (128, 128))
        sampler = prompt['5']['inputs']
        self.assertEqual((sampler['steps'], sampler['cfg']), (1, 1.0))
        for node_id, text in (('6', 'A quiet lake.'), ('7', '')):
            self.assertEqual(prompt[node_id]['inputs'], {'clip': ['2', 0], 'text': text})
        self.assertNotIn('9', prompt)
        self.assertEqual(prompt['8']['class_type'], 'VAEDecode')
        self.assertEqual(prompt['9000'], {'class_type': 'PreviewImage', 'inputs': {'images': ['8', 0]}})

    def test_qwen_image_rejects_worker_without_preview_node(self):
        with patch.object(h3_run, 'get', return_value={}), self.assertRaises(console.SwitchError) as error:
            console.warmup_prompt('qwenimage')
        self.assertEqual(error.exception.code, 'warmup_failed')


class ManualPromptTests(unittest.TestCase):
    PROMPT_ID = 'fc7ed3ae-af82-4b53-872c-8fd45e2fb0a3'
    WORKERS = ((45, 1000),)
    PROMPT = {'1': {'class_type': 'PreviewImage', 'inputs': {}}}

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(gpu_handoff, 'STATE_FILE', directory / 'handoff.json'))
        stack.enter_context(patch.object(coord, 'LOCK_FILE', directory / 'gpu.lock'))
        self.ticket = directory / 'gpu.ticket'
        stack.enter_context(patch.object(coord, 'TICKET_FILE', self.ticket))
        stack.enter_context(patch.object(console, '_manual_session', ('qwenimage', self.WORKERS)))
        stack.enter_context(patch.object(console, 'invalidate_status'))
        stack.enter_context(patch.object(console, 'log'))
        self.workers = stack.enter_context(patch.object(console, 'managed_workers', return_value=self.WORKERS))
        self.submit = stack.enter_context(patch.object(console, '_submit'))
        self.wait = stack.enter_context(patch.object(console, '_wait_prompt'))

    def post(self, body=None, *, origin=console.MANUAL_ORIGIN, send=None):
        body = {'prompt': self.PROMPT} if body is None else body
        handler = make_handler('/api/manual/prompt', body=json.dumps(body).encode('utf-8'), origin=origin)
        handler._send.side_effect = send
        handler.do_POST()
        handler._send.assert_called_once()
        code, payload = handler._send.call_args.args
        self.assertFalse(console._switch_lock.locked())
        self.assertEqual(coord.gpu_lock_status(), 'free')
        return code, json.loads(payload)

    def assert_admitted(self):
        self.assertEqual(coord.gpu_lock_status(), 'busy')
        self.assertTrue(console._switch_lock.locked())
        record = gpu_handoff.read_status()
        self.assertEqual((record['source'], record['target']), ('console-manual', 'qwenimage'))

    def test_manual_response_is_sent_before_wait_and_locks_stay_held(self):
        metadata = {'client_id': 'browser', 'extra_data': {'extra_pnginfo': {}},
                    'partial_execution_targets': ['1'], 'front': False, 'number': 0}
        result = {'prompt_id': self.PROMPT_ID, 'number': 0, 'node_errors': {}}
        events = []

        def submit(*args, **kwargs):
            self.assert_admitted()
            gpu_handoff.mark_submission_started(self.PROMPT_ID)
            events.append('submit')
            return result

        def respond(*args):
            self.assert_admitted()
            events.append('response')

        def wait(prompt_id, *, timeout):
            self.assert_admitted()
            events.append('wait')
            gpu_handoff.mark_submission_terminal(prompt_id)

        self.submit.side_effect = submit
        self.wait.side_effect = wait
        code, payload = self.post(dict(metadata, prompt=self.PROMPT, prompt_id='untrusted', unexpected=True),
                                  send=respond)
        self.assertEqual((code, payload), (200, result))
        self.assertEqual(events, ['submit', 'response', 'wait'])
        self.submit.assert_called_once_with(self.PROMPT, fresh_ticket=True, metadata=metadata, minimum_free_mib=0)
        self.wait.assert_called_once_with(self.PROMPT_ID, timeout=3600)
        self.assertEqual(gpu_handoff.read_status()['phase'], 'finished')

    def test_validation_payload_is_forwarded_without_waiting(self):
        rejection = {'error': {'type': 'prompt_outputs_failed_validation', 'message': 'bad node'},
                     'node_errors': {'1': {'errors': [{'type': 'required_input_missing'}]}}}
        response = HTTPError(console.COMFY_URL + '/prompt', 400, 'Bad Request', None,
                             io.BytesIO(json.dumps(rejection).encode('utf-8')))
        with patch.object(console, '_submit', scheduler._submit), patch('gpu_render.check_submit'), \
                patch.object(scheduler.urllib.request, 'build_opener') as build:
            build.return_value.open.side_effect = response
            self.assertEqual(self.post(), (400, rejection))
        self.wait.assert_not_called()
        self.assertFalse(self.ticket.exists())
        self.assertEqual(gpu_handoff.read_status()['outcome'], 'recovery_not_permitted')

    def test_changed_workers_refuse_admission_before_submission(self):
        self.workers.return_value = ((45, 1001),)
        code, payload = self.post()
        self.assertEqual(code, 409)
        self.assertTrue(payload['error']['message'])
        self.assertEqual(payload['node_errors'], {})
        self.submit.assert_not_called()
        self.wait.assert_not_called()
        self.assertEqual(gpu_handoff.read_status()['phase'], 'idle')

    def test_bad_origin_and_empty_workflow_refuse_before_admission(self):
        self.assertEqual(self.post(origin='https://example.test'), (403, {}))
        code, payload = self.post({'prompt': {}})
        self.assertEqual(code, 400)
        self.assertTrue(payload['error']['message'])
        self.assertEqual(payload['node_errors'], {})
        self.workers.assert_not_called()
        self.submit.assert_not_called()

    def test_after_acceptance_uncertain_wait_journals_prompt_without_second_response(self):
        def submit(*args, **kwargs):
            gpu_handoff.mark_submission_started(self.PROMPT_ID)
            return {'prompt_id': self.PROMPT_ID}

        self.submit.side_effect = submit
        self.wait.side_effect = scheduler.SchedulerError('history unavailable')
        self.assertEqual(self.post(send=Mock(side_effect=BrokenPipeError)),
                         (200, {'prompt_id': self.PROMPT_ID}))
        self.wait.assert_called_once_with(self.PROMPT_ID, timeout=3600)
        record = gpu_handoff.read_status()
        self.assertEqual((record['phase'], record['outcome'], record['prompt_id']),
                         ('failed', 'submission_unknown', self.PROMPT_ID))
