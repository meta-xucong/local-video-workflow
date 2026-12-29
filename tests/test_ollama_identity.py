import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import vram_scheduler as scheduler


class OllamaListenerCommandTests(unittest.TestCase):
    def snapshot(self, command):
        local = os.path.abspath(os.path.join('test-user', 'AppData', 'Local'))
        exe = os.path.join(local, 'Programs', 'Ollama', 'ollama.exe')
        listener = {'pid': 42, 'ppid': 1, 'exe': exe, 'cmd': command(exe),
                    'created': '1234567', 'sameUser': True}
        return {'listener': 42, 'started': '1234567', 'processes': [listener],
                'localAppData': local}

    def identify(self, snapshot):
        with patch.object(scheduler, '_ollama_windows_query', return_value=json.dumps(snapshot)):
            return scheduler._managed_ollama_listener(time.monotonic() + 10)

    def test_equivalent_windows_paths_and_quotes(self):
        for command in (
                lambda exe: f'"{exe}" serve',
                lambda exe: f'"{exe.replace(chr(92), "/")}" serve',
                lambda exe: f'"{exe.replace(chr(92), "/", 2)}" serve',
                lambda exe: f'"{exe.replace(chr(92), "/").upper()}" SERVE',
                lambda exe: f'{exe} serve'):
            with self.subTest(command=command):
                self.assertIsNotNone(self.identify(self.snapshot(command)))

    def test_rejects_ambiguous_or_malicious_commands(self):
        for command in (
                lambda e: f'"{e}" serve --extra',
                lambda e: f'"{e}" serve & calc',
                lambda e: f'"{e}" serve\nmalicious',
                lambda e: f'"{e} serve',
                lambda e: f'"{e}"" serve',
                lambda e: f'"{e}.evil" serve',
                lambda e: f'"{e}" run',
                lambda e: f'"{e}" serve ',
                lambda e: f'"{e}" "serve"'):
            with self.subTest(command=command):
                self.assertIsNone(self.identify(self.snapshot(command)))

    def test_space_in_executable_requires_quotes(self):
        snapshot = self.snapshot(lambda e: f'"{e}" serve')
        snapshot['localAppData'] = snapshot['localAppData'].replace('test-user', 'test user')
        listener = snapshot['processes'][0]
        listener['exe'] = listener['exe'].replace('test-user', 'test user')
        listener['cmd'] = f'"{listener["exe"]}" serve'
        self.assertIsNotNone(self.identify(snapshot))
        listener['cmd'] = f'{listener["exe"]} serve'
        self.assertIsNone(self.identify(snapshot))

    def test_other_identity_checks_remain_enforced(self):
        snapshot = self.snapshot(lambda e: f'"{e}" serve')
        for field, value in (('sameUser', False), ('created', '0'),
                             ('exe', os.path.abspath('foreign.exe'))):
            with self.subTest(field=field):
                modified = {**snapshot, 'processes': [{**snapshot['processes'][0], field: value}]}
                self.assertIsNone(self.identify(modified))
        worker = {'pid': 43, 'ppid': 99, 'exe': snapshot['processes'][0]['exe'],
                  'cmd': '', 'created': '1234568', 'sameUser': True}
        self.assertIsNone(self.identify({**snapshot, 'processes': snapshot['processes'] + [worker]}))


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
        # The revalidated listener is accepted, but the stop command re-checks the
        # original process StartTime; a restarted listener fails that identity gate.
        owner = {'pid': 42, 'created': '1234567'}
        with patch.object(scheduler, 'ollama_loaded_models', return_value=[]), \
                patch.object(scheduler, '_managed_ollama_listener', return_value={**owner, 'created': '7654321'}), \
                patch.object(scheduler, '_pause'), \
                patch.object(scheduler.subprocess, 'run', side_effect=RuntimeError('listener identity changed')) as stop:
            with self.assertRaises(RuntimeError):
                scheduler._stop_ollama_after_release(owner, time.monotonic() + 20)
        stop.assert_called_once()

    def test_revalidated_restarted_listener_is_stopped_instead_of_rejected(self):
        # A supervised Ollama can replace its loopback listener while unloading a
        # model. The replacement is still the sole, same-user, managed listener,
        # so _stop_ollama_after_release must revalidate the identity and stop the
        # current PID rather than rejecting the legitimate restart.
        original = {'pid': 42, 'created': '1234567'}
        restarted = {'pid': 43, 'created': '7654321'}
        with patch.object(scheduler, 'ollama_loaded_models', side_effect=[[], None]), \
                patch.object(scheduler, '_managed_ollama_listener', side_effect=[restarted]) as identity, \
                patch.object(scheduler, '_pause'), \
                patch.object(scheduler.subprocess, 'run') as stop, \
                patch.object(scheduler, '_ollama_port_free', return_value=True), \
                patch.object(scheduler, '_ollama_process_present', return_value=False):
            self.assertTrue(scheduler._stop_ollama_after_release(original, time.monotonic() + 20))
        identity.assert_called_once()
        stop.assert_called_once()
        # The kill command must target the revalidated listener PID, not the original.
        self.assertIn('$p=Get-Process -Id 43', stop.call_args.args[0][-1])
