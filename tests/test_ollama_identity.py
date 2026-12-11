import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import vram_scheduler as scheduler


class OllamaShutdownTests(unittest.TestCase):
    def test_retries_disappearing_worker_snapshot_without_repeating_mutation(self):
        owner = {'pid': 42, 'created': '1234567'}
        with patch.object(scheduler, 'ollama_loaded_models', side_effect=[[], None]), \
                patch.object(scheduler, '_managed_ollama_listener', side_effect=[None, owner]) as identity, \
                patch.object(scheduler, '_pause'), \
                patch.object(scheduler.subprocess, 'run') as stop, \
                patch.object(scheduler, '_ollama_port_free', return_value=True), \
                patch.object(scheduler, '_ollama_process_present', return_value=False):
            self.assertTrue(scheduler._stop_ollama_after_release(owner, time.monotonic() + 20))
        self.assertEqual(identity.call_count, 2)
        stop.assert_called_once()

    def test_refuses_changed_listener_even_if_models_empty(self):
        owner = {'pid': 42, 'created': '1234567'}
        with patch.object(scheduler, 'ollama_loaded_models', return_value=[]), \
                patch.object(scheduler, '_managed_ollama_listener', return_value={**owner, 'created': '7654321'}), \
                patch.object(scheduler.subprocess, 'run') as stop:
            with self.assertRaises(scheduler.SchedulerError):
                scheduler._stop_ollama_after_release(owner, time.monotonic() + 20)
        stop.assert_not_called()
