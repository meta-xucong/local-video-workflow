import io
import sys
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import vram_scheduler as scheduler


class OllamaResidencyTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        for name, value in (
            ('OLLAMA_URL', 'http://127.0.0.1:11434'),
            ('OLLAMA_MODEL', 'test-qwen:latest'),
            ('RECALL_KEEP', '30m'),
        ):
            stack.enter_context(patch.object(scheduler, name, value))
        self.http = stack.enter_context(patch.object(scheduler, '_http_json'))
        self.listener = stack.enter_context(patch.object(
            scheduler, '_managed_ollama_listener', return_value={'pid': 42, 'created': '12345'}))
        self.free = stack.enter_context(patch.object(scheduler, 'gpu_free_mib', return_value=7000))
        stack.enter_context(patch.object(scheduler, 'comfy_state', return_value='offline'))
        stack.enter_context(patch.object(scheduler, 'other_comfy_processes_present', return_value=False))
        self.pause = stack.enter_context(patch.object(scheduler, '_pause'))
        self.stdout = stack.enter_context(redirect_stdout(io.StringIO()))
        self.error = Mock()

    def models(self, **fields):
        return {'models': [{'name': scheduler.OLLAMA_MODEL, **fields}]}

    def requests(self, endpoint):
        return [call for call in self.http.call_args_list if call.args[0].endswith(endpoint)]

    def test_existing_gpu_model_renews_explicit_keep_and_rechecks_residency(self):
        gpu = self.models(size_vram=23_000_000_000)
        self.http.side_effect = [gpu, {'done': True, 'done_reason': 'load'}, gpu]
        self.assertTrue(scheduler.do_recall(keep='2h', on_error=self.error))
        self.assertEqual([c.args[0].rsplit('/', 1)[-1] for c in self.http.call_args_list],
                         ['ps', 'generate', 'ps'])
        self.assertEqual(self.requests('/api/generate')[0].args[1], {
            'model': 'test-qwen:latest', 'prompt': '', 'stream': False, 'keep_alive': '2h',
        })
        self.assertIn('size_vram=23000000000', self.stdout.getvalue())
        self.error.assert_not_called()

    def test_fresh_load_uses_cold_headroom_and_polls_until_gpu_resident(self):
        empty = {'models': []}
        self.free.side_effect = [31000, 7000]
        self.http.side_effect = [empty, {'done': True}, empty, self.models(size_vram=10)]
        self.assertTrue(scheduler.do_recall(on_error=self.error))
        self.assertEqual(len(self.requests('/api/ps')), 3)
        self.assertEqual(self.requests('/api/generate')[0].args[1]['keep_alive'], '30m')
        self.pause.assert_called_once()

    def test_confirmed_offline_service_enters_cold_load_path(self):
        self.free.side_effect = [31000, 31000, 7000]
        self.http.side_effect = [URLError(ConnectionRefusedError()), {'done': True}, self.models(size_vram=100)]
        with patch.object(scheduler, '_ollama_port_free', return_value=True), \
                patch.object(scheduler, '_ollama_process_present', return_value=False), \
                patch.object(scheduler, '_start_ollama', return_value=[]) as start:
            self.assertTrue(scheduler.do_recall(keep='2h', on_error=self.error))
        start.assert_called_once()
        self.assertEqual(self.requests('/api/generate')[0].args[1]['keep_alive'], '2h')

    def test_fresh_load_does_not_mutate_with_insufficient_headroom(self):
        self.http.return_value = {'models': []}
        self.assertFalse(scheduler.do_recall(on_error=self.error))
        self.assertEqual(self.requests('/api/generate'), [])

    def test_cpu_or_unknown_existing_residency_is_not_treated_as_renewal(self):
        for fields in ({}, {'size_vram': 0}, {'size_vram': True}, {'size_vram': '100'}, {'size_vram': -1}):
            with self.subTest(fields=fields):
                self.http.reset_mock()
                self.error.reset_mock()
                self.http.return_value = self.models(**fields)
                self.assertFalse(scheduler.do_recall(on_error=self.error))
                self.assertEqual(self.requests('/api/generate'), [])
                self.assertIn('size_vram', self.error.call_args.args[0])

    def test_acknowledgement_is_not_success_without_post_request_gpu_residency(self):
        self.http.side_effect = [self.models(size_vram=100), {'done': True}, self.models(size_vram=0)]
        self.assertFalse(scheduler.do_recall(on_error=self.error))
        self.assertEqual(len(self.requests('/api/generate')), 1)
        self.assertIn('size_vram=0', self.error.call_args.args[0])

    def test_rejected_renewal_is_not_success(self):
        self.http.side_effect = [self.models(size_vram=100), {'done': False}]
        self.assertFalse(scheduler.do_recall(keep=-1, on_error=self.error))
        self.assertEqual(self.requests('/api/generate')[0].args[1]['keep_alive'], -1)
        self.assertIn('未确认请求', self.error.call_args.args[0])

    def test_existing_gpu_model_with_unverified_headroom_does_not_renew(self):
        self.http.return_value = self.models(size_vram=100)
        self.free.return_value = None
        self.assertFalse(scheduler.do_recall(on_error=self.error))
        self.assertEqual(self.requests('/api/generate'), [])

    def test_transient_post_renewal_probe_retries_without_replaying_mutation(self):
        gpu = self.models(size_vram=100)
        self.http.side_effect = [gpu, {'done': True}, TimeoutError('probe'), gpu]
        self.assertTrue(scheduler.do_recall(on_error=self.error))
        self.pause.assert_called_once()
        self.assertEqual(len(self.requests('/api/generate')), 1)

    def test_listener_change_after_renewal_prevents_success(self):
        # A restart after the renewal is accepted (the revalidated listener is
        # still the managed one); success is confirmed by the final residency poll.
        gpu = self.models(size_vram=100)
        self.listener.side_effect = [{'pid': 42}, {'pid': 42}, {'pid': 43}]
        self.http.side_effect = [gpu, {'done': True}, gpu, gpu]
        self.assertTrue(scheduler.do_recall(on_error=self.error))
        self.assertEqual(len(self.requests('/api/generate')), 1)

    def test_listener_change_prevents_renewal(self):
        # A restart before the renewal is accepted; the revalidated listener is
        # used for the keep_alive renewal. The final confirmation re-reads the
        # identity a third time.
        gpu = self.models(size_vram=100)
        self.http.side_effect = [gpu, {'done': True}, gpu]
        self.listener.side_effect = [{'pid': 42}, {'pid': 43}, {'pid': 43}]
        self.assertTrue(scheduler.do_recall(on_error=self.error))
        self.assertEqual(len(self.requests('/api/generate')), 1)

    def test_unknown_listener_prevents_renewal(self):
        # An unidentifiable listener (None) is never accepted for renewal.
        self.http.return_value = self.models(size_vram=100)
        self.listener.side_effect = [{'pid': 42}, None]
        self.assertFalse(scheduler.do_recall(on_error=self.error))
        self.assertEqual(self.requests('/api/generate'), [])

    def test_refuses_foreign_or_additional_models(self):
        foreign = {'name': 'other:latest', 'size_vram': 10}
        for models in ([foreign], [foreign, {'name': scheduler.OLLAMA_MODEL, 'size_vram': 10}]):
            with self.subTest(models=models):
                self.http.reset_mock()
                self.http.return_value = {'models': models}
                self.assertFalse(scheduler.do_recall(on_error=self.error))
                self.assertEqual(self.requests('/api/generate'), [])

    def test_name_only_api_does_not_hide_models_without_gpu_metadata(self):
        self.http.return_value = self.models(size_vram=0)
        self.assertEqual(scheduler.ollama_loaded_models(), [scheduler.OLLAMA_MODEL])
        self.http.return_value = self.models()
        self.assertEqual(scheduler.ollama_loaded_models(), [scheduler.OLLAMA_MODEL])
