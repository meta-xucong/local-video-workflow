import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import comfy_interlock
import gpu_coordination as coord
import gpu_handoff as handoff
import vram_scheduler as scheduler


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = root / 'state.json'
        self.ticket = root / 'gpu.ticket'
        self.ticket.write_text('test-ticket', encoding='ascii')
        self.enterContext(patch.object(handoff, 'STATE_FILE', self.state))
        self.enterContext(patch.object(coord, 'LOCK_FILE', root / 'gpu.lock'))
        self.enterContext(patch.object(coord, 'TICKET_FILE', self.ticket))
        self.comfy = self.enterContext(patch.object(coord, 'comfy_state', return_value='idle'))
        self.other_workers = self.enterContext(patch.object(coord, 'other_comfy_processes_present', return_value=False))
        self.workers = self.enterContext(patch.object(comfy_interlock, 'managed_workers', return_value=[{'pid': 123}]))
        self.history = self.enterContext(patch.object(coord, 'read_json'))
        self.prompt_id = str(uuid4())

    def uncertain(self, prompt_id):
        with self.assertRaises(TimeoutError), handoff.tracked_handoff('test', 'comfyui'):
            handoff.mark_submission_started(prompt_id)
            raise TimeoutError('response lost')

    def reconcile(self, expected=None):
        with coord.gpu_session():
            return handoff.reconcile_submission(expected)

    def test_client_uuid_is_durable_before_post_and_survives_lost_response(self):
        sent_ids = []

        def open_request(request, *, timeout):
            sent = json.loads(request.data)['prompt_id']
            sent_ids.append(sent)
            self.assertEqual(str(UUID(sent)), sent)
            self.assertEqual(handoff.read_status()['prompt_id'], sent)
            self.assertEqual(handoff.read_status()['phase'], 'generating')
            raise TimeoutError('response lost')

        with patch('gpu_render.check_submit'), patch.object(scheduler.urllib.request, 'build_opener') as build:
            build.return_value.open.side_effect = open_request
            with self.assertRaises(scheduler.SchedulerError), coord.gpu_session():
                with handoff.tracked_handoff('test', 'comfyui'):
                    scheduler._submit({'a': 'workflow'})
        status = handoff.read_status()
        self.assertEqual(sent_ids, [status['prompt_id']])
        self.assertEqual(status['outcome'], 'submission_unknown')

    def test_post_cannot_replace_the_journaled_uuid(self):
        with patch('gpu_render.check_submit'), patch.object(scheduler.urllib.request, 'build_opener') as build:
            reply = build.return_value.open.return_value.__enter__.return_value
            reply.read.return_value = json.dumps({'prompt_id': self.prompt_id})
            with self.assertRaises(scheduler.SchedulerError), coord.gpu_session():
                with handoff.tracked_handoff('test', 'comfyui'):
                    scheduler._submit({'a': 'workflow'})
        self.assertNotEqual(handoff.read_status()['prompt_id'], self.prompt_id)
        self.assertEqual(handoff.read_status()['outcome'], 'submission_unknown')

    def test_parent_failure_does_not_drop_child_submission_id(self):
        with self.assertRaises(RuntimeError), handoff.tracked_handoff('parent', 'comfyui'):
            child = handoff.Tracker('child', 'comfyui')
            child.mark_submission_started(self.prompt_id)
            child.fail('TimeoutError', 'submission_unknown')
            raise RuntimeError('child failed')
        self.assertEqual(handoff.read_status()['prompt_id'], self.prompt_id)
        self.assertEqual(handoff.read_status()['outcome'], 'submission_unknown')

    def test_online_terminal_history_unblocks_and_is_idempotent(self):
        for terminal, completed in (('success', True), ('error', False)):
            with self.subTest(terminal=terminal):
                if self.state.exists():
                    self.state.unlink()
                self.history.reset_mock()
                self.uncertain(self.prompt_id)
                self.history.return_value = {self.prompt_id: {'status': {'status_str': terminal, 'completed': completed}}}
                with self.assertRaises(coord.GpuBusy):
                    handoff.require_reconciled_submission()
                status = self.reconcile(self.prompt_id)
                self.assertEqual(status['prompt_id'], self.prompt_id)
                self.assertEqual(status['outcome'], 'history_' + terminal)
                self.assertEqual(status['failure'], 'TimeoutError')
                handoff.require_reconciled_submission()
                before = self.state.read_bytes()
                self.assertEqual(self.reconcile(self.prompt_id)['outcome'], status['outcome'])
                self.assertEqual(self.state.read_bytes(), before)
                self.history.assert_called_once_with(coord.COMFY_URL, '/history/' + self.prompt_id)

    def test_missing_malformed_or_unrelated_history_leaves_journal_unchanged(self):
        self.uncertain(self.prompt_id)
        before = self.state.read_bytes()
        for history in ({}, [], {'unrelated': {'status': {'status_str': 'success', 'completed': True}}},
                        {self.prompt_id: {'status': {'status_str': 'success', 'completed': False}}},
                        {self.prompt_id: {'status': {'status_str': 'error'}}}):
            with self.subTest(history=history):
                self.history.return_value = history
                with self.assertRaises(coord.GpuBusy):
                    self.reconcile()
                self.assertEqual(self.state.read_bytes(), before)

    def test_queue_or_managed_process_change_keeps_blocked(self):
        self.uncertain(self.prompt_id)
        self.history.return_value = {self.prompt_id: {'status': {'status_str': 'success', 'completed': True}}}
        before = self.state.read_bytes()
        self.comfy.side_effect = ('idle', 'busy')
        with self.assertRaises(coord.GpuBusy):
            self.reconcile()
        self.comfy.side_effect = None
        self.workers.side_effect = ([{'pid': 123}], [{'pid': 456}])
        with self.assertRaises(coord.GpuBusy):
            self.reconcile()
        self.assertEqual(self.state.read_bytes(), before)

    def test_stale_id_or_missing_lock_never_queries_history(self):
        self.uncertain(self.prompt_id)
        with self.assertRaises(coord.GpuBusy):
            handoff.reconcile_submission(self.prompt_id)
        with self.assertRaises(coord.GpuBusy):
            self.reconcile(str(uuid4()))
        self.history.assert_not_called()

    def test_offline_requires_absence_of_workers_and_preserves_unknown_outcome(self):
        self.uncertain(self.prompt_id)
        self.comfy.return_value = 'offline'
        self.other_workers.return_value = None
        with self.assertRaises(coord.GpuBusy):
            self.reconcile()
        self.other_workers.return_value = False
        with self.assertRaises(coord.GpuBusy):
            handoff.require_reconciled_submission()
        self.assertEqual(self.reconcile()['outcome'], 'comfy_stopped_outcome_unknown')
        handoff.require_reconciled_submission()
        self.history.assert_not_called()

    def test_old_records_read_and_can_clear_when_comfy_is_confirmed_stopped(self):
        self.uncertain(None)
        record = json.loads(self.state.read_bytes())
        del record['prompt_id']
        self.state.write_text(json.dumps(record), encoding='utf-8')
        with self.assertRaises(coord.GpuBusy):
            self.reconcile()
        self.comfy.return_value = 'offline'
        self.assertEqual(self.reconcile()['outcome'], 'comfy_stopped_outcome_unknown')
        self.history.assert_not_called()

    def test_cli_invokes_reconciliation_without_clearing_gpu_services(self):
        self.uncertain(self.prompt_id)
        self.comfy.return_value = 'offline'
        output = io.StringIO()
        with redirect_stdout(output), patch.object(scheduler, 'do_recall') as recall:
            self.assertEqual(scheduler.main(['reconcile', '--prompt-id', self.prompt_id]), 0)
        self.assertEqual(json.loads(output.getvalue())['outcome'], 'comfy_stopped_outcome_unknown')
        recall.assert_not_called()

    def test_journal_write_failure_does_not_hide_submission_error(self):
        write = handoff._write

        def disk_error(record):
            if record['phase'] == 'failed':
                raise PermissionError('state is read-only')
            write(record)

        with patch.object(handoff, '_write', side_effect=disk_error):
            with self.assertRaisesRegex(TimeoutError, 'response lost') as caught:
                self.uncertain_and_raise()
        self.assertEqual(handoff.read_status()['phase'], 'generating')
        self.assertEqual(handoff.read_status()['prompt_id'], self.prompt_id)
        self.assertIn('read-only', caught.exception.__notes__[0])

    def test_second_interruption_during_recovery_is_journaled(self):
        with patch.object(handoff, '_recover', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                with handoff.tracked_handoff('test', 'comfyui') as tracker:
                    tracker.allow_recovery()
                    raise RuntimeError('operation failed')
        status = handoff.read_status()
        self.assertEqual(status['phase'], 'failed')
        self.assertEqual(status['failure'], 'RuntimeError')
        self.assertEqual(status['outcome'], 'recovery_interrupted')

    def uncertain_and_raise(self):
        with handoff.tracked_handoff('test', 'comfyui'):
            handoff.mark_submission_started(self.prompt_id)
            raise TimeoutError('response lost')
