"""Release regressions: bounded renewal recovery without force-stopping models."""
import io
import sys
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import vram_scheduler as scheduler


class ReleaseRetryTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.now = 0.0
        stack.enter_context(patch.object(scheduler.time, 'monotonic', side_effect=lambda: self.now))
        stack.enter_context(patch.object(scheduler, '_pause', side_effect=self.advance))
        stack.enter_context(patch.object(scheduler, 'RELEASE_TIMEOUT', 12))
        stack.enter_context(patch.object(scheduler, 'OLLAMA_MODEL', 'test-qwen:latest'))
        stack.enter_context(patch.object(scheduler, 'OLLAMA_URL', 'http://127.0.0.1:11434'))
        stack.enter_context(patch('comfy_interlock.require_managed_guard'))
        self.models = stack.enter_context(patch.object(
            scheduler, 'ollama_loaded_models', return_value=['test-qwen:latest']))
        self.owner = {'pid': 42, 'created': '12345'}
        self.identity = stack.enter_context(patch.object(
            scheduler, '_managed_ollama_listener', return_value=self.owner))
        self.sent = []
        self.unload = stack.enter_context(patch.object(scheduler, '_set_residence', side_effect=self.send))
        self.stop = stack.enter_context(patch.object(scheduler, '_stop_ollama_after_release', return_value=True))
        self.free = stack.enter_context(patch.object(scheduler, 'gpu_free_mib', return_value=31000))
        self.stderr = stack.enter_context(redirect_stderr(io.StringIO()))
        stack.enter_context(redirect_stdout(io.StringIO()))
        self.errors = []

    def advance(self, deadline, interval):
        self.now += scheduler._remaining(deadline, interval)

    def send(self, keep, deadline):
        scheduler._remaining(deadline, 1)
        self.assertEqual(keep, 0)
        self.sent.append(self.now)

    def release(self):
        return scheduler.do_release(on_error=self.errors.append)

    def test_reasserts_acknowledged_unload_then_requires_empty_snapshot(self):
        self.models.side_effect = lambda **_: [] if len(self.sent) >= 2 else ['test-qwen:latest']
        self.assertTrue(self.release())
        self.assertEqual(self.sent, [0, 5])
        self.stop.assert_called_once()
        self.free.assert_called_once()
        self.assertIn('第 2 次', self.stderr.getvalue())
        self.assertFalse(self.errors)

    def test_timeout_is_bounded_and_never_stops_resident_model(self):
        self.assertFalse(self.release())
        self.assertEqual(self.sent, [0, 5, 10])
        self.stop.assert_not_called()
        self.assertIn('elapsed=12.0s', self.errors[0])
        self.assertIn('unload_attempts=3', self.errors[0])
        self.assertIn("last_loaded=['test-qwen:latest']", self.errors[0])

    def test_initial_foreign_or_duplicate_models_never_mutate(self):
        for loaded in (['other:latest'], ['test-qwen:latest'] * 2):
            with self.subTest(loaded=loaded):
                self.models.return_value = loaded
                self.assertFalse(self.release())
        self.unload.assert_not_called()
        self.stop.assert_not_called()

    def test_foreign_duplicate_unknown_or_offline_during_poll_never_replays(self):
        for snapshot in (['other:latest'], ['test-qwen:latest'] * 2, None):
            with self.subTest(snapshot=snapshot):
                self.models.side_effect = [['test-qwen:latest'], snapshot]
                self.unload.reset_mock()
                self.assertFalse(self.release())
                self.unload.assert_called_once()
        self.stop.assert_not_called()

    def test_probe_failure_aborts_without_blind_mutation_retry(self):
        self.models.side_effect = [['test-qwen:latest'], scheduler.SchedulerError('bad ps')]
        self.assertFalse(self.release())
        self.unload.assert_called_once()
        self.stop.assert_not_called()
        self.assertIn('snapshot_current=False', self.errors[0])

    def test_unknown_listener_during_poll_aborts_before_retry(self):
        self.identity.side_effect = [self.owner, self.owner, self.owner, self.owner, None]
        self.unload.reset_mock()
        self.assertFalse(self.release())
        self.unload.assert_called_once()
        self.stop.assert_not_called()
        self.assertIn('无法确认 Ollama 监听进程身份', self.errors[0])

    def test_restarted_listener_is_revalidated_and_polling_continues(self):
        # A supervised Ollama may replace its loopback listener while the model
        # is still resident. The revalidated managed listener is accepted and the
        # residency poll continues; the restart alone must not abort the release.
        restarted = {'pid': 43, 'created': '99999'}
        self.identity.side_effect = [self.owner, self.owner, restarted, restarted, restarted, restarted, restarted, restarted]
        self.models.side_effect = lambda **_: [] if len(self.sent) >= 2 else ['test-qwen:latest']
        self.assertTrue(self.release())
        self.assertEqual(self.sent, [0, 5])
        self.stop.assert_called_once()
        self.assertFalse(self.errors)

    def test_unknown_listener_during_poll_aborts_before_retry(self):
        self.identity.side_effect = [self.owner, self.owner, self.owner, self.owner, None]
        self.unload.reset_mock()
        self.assertFalse(self.release())
        self.unload.assert_called_once()
        self.stop.assert_not_called()
        self.assertIn('无法确认 Ollama 监听进程身份', self.errors[0])

    def test_unconfirmed_post_is_not_replayed(self):
        self.unload.side_effect = scheduler.SchedulerError('unconfirmed generate')
        self.assertFalse(self.release())
        self.unload.assert_called_once()
        self.stop.assert_not_called()
        self.assertIn('unload_attempts=1', self.errors[0])
        self.assertIn('snapshot_current=False', self.errors[0])

    def test_second_unconfirmed_post_is_not_replayed(self):
        def ack_then_fail(keep, deadline):
            self.send(keep, deadline)
            if len(self.sent) == 2:
                raise scheduler.SchedulerError('second request timed out')
        self.unload.side_effect = ack_then_fail
        self.assertFalse(self.release())
        self.assertEqual(self.sent, [0, 5])
        self.stop.assert_not_called()

    def test_initial_identity_unknown_or_changed_prevents_first_post(self):
        for identities in ([None], [self.owner, {'pid': 43}]):
            with self.subTest(identities=identities):
                self.identity.side_effect = identities
                self.assertFalse(self.release())
        self.unload.assert_not_called()
        self.stop.assert_not_called()

    def test_slow_initial_identity_check_cannot_start_post_after_deadline(self):
        def slow_identity(deadline):
            self.now = 12
            return self.owner
        self.identity.side_effect = slow_identity
        self.assertFalse(self.release())
        self.unload.assert_not_called()
        self.assertIn('unload_attempts=0', self.errors[0])

    def test_late_post_ack_does_not_reset_deadline(self):
        def late_ack(keep, deadline):
            self.send(keep, deadline)
            self.now = 12
        self.unload.side_effect = late_ack
        self.assertFalse(self.release())
        self.assertEqual(self.sent, [0])
        self.stop.assert_not_called()

    def test_request_duration_is_not_busy_replayed(self):
        def slow_ack(keep, deadline):
            self.send(keep, deadline)
            self.now += 3
        self.unload.side_effect = slow_ack
        self.assertFalse(self.release())
        self.assertEqual(self.sent, [0, 8])  # Five seconds after the acknowledgement.
        self.stop.assert_not_called()

    def test_empty_snapshot_still_requires_verified_exit(self):
        self.models.side_effect = [['test-qwen:latest'], []]
        self.stop.return_value = False
        self.assertFalse(self.release())
        self.free.assert_not_called()

    def test_empty_snapshot_still_requires_physical_headroom(self):
        for free in (None, 26999):
            with self.subTest(free=free):
                self.models.side_effect = [['test-qwen:latest'], []]
                self.free.return_value = free
                self.assertFalse(self.release())

    def test_initially_empty_service_requires_shutdown_without_unload(self):
        self.models.return_value = []
        self.assertTrue(self.release())
        self.unload.assert_not_called()
        self.stop.assert_called_once()

    def test_real_request_rejects_non_acknowledgement(self):
        # Exercise the real request validator independently from the loop mock.
        with patch.object(scheduler, '_http_json', return_value={'done': False}):
            with self.assertRaises(scheduler.SchedulerError):
                original_set_residence(0, 12)


original_set_residence = scheduler._set_residence

if __name__ == '__main__':
    unittest.main()
