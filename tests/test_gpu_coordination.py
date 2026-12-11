import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import URLError

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import comfy_interlock
import gpu_coordination as coord
import gpu_handoff as handoff
import gpu_render as render
import gpu_switch_console as console
import vram_scheduler as scheduler


class AdmissionTests(unittest.TestCase):
    def test_lock_is_nonblocking_across_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'gpu.lock'
            code = ('from pathlib import Path\nimport sys, gpu_coordination as c\n'
                    'c.LOCK_FILE=Path(sys.argv[1])\ntry:\n with c.gpu_session(): pass\n'
                    'except c.GpuBusy: sys.exit(6)\n')
            cmd = [sys.executable, '-c', code, str(path)]
            with patch.object(coord, 'LOCK_FILE', path):
                with coord.gpu_session():
                    self.assertEqual(subprocess.run(cmd, cwd=SCRIPTS, timeout=10).returncode, 6)
                self.assertEqual(subprocess.run(cmd, cwd=SCRIPTS, timeout=10).returncode, 0)

    def test_refusal_is_offline_only_if_managed_task_not_starting(self):
        with patch.object(coord, 'read_json', side_effect=URLError(ConnectionRefusedError())), \
                patch.object(coord, '_task_state', return_value='Running') as task:
            self.assertEqual(coord.comfy_snapshot(), ('unknown', None))
            task.return_value = 'Ready'
            self.assertEqual(coord.comfy_snapshot(), ('offline', None))

    def test_bad_queue_and_timeout_do_not_mean_idle(self):
        with patch.object(coord, 'read_json', return_value={'queue_running': []}):
            self.assertEqual(coord.comfy_state(), 'unknown')
        with patch.object(coord, 'read_json', side_effect=TimeoutError):
            self.assertEqual(coord.comfy_state(), 'unknown')

    def test_stop_rechecks_queue_and_does_not_touch_unmanaged_listener(self):
        with patch.object(coord, 'comfy_state', return_value='idle') as state, \
                patch.object(coord, '_task_state', return_value='Ready') as task, \
                patch.object(coord, '_task_action') as action:
            self.assertFalse(coord.stop_comfy_if_idle())
            task.return_value = 'Running'
            state.side_effect = ['idle', 'busy']
            self.assertFalse(coord.stop_comfy_if_idle())
            action.assert_not_called()


class TransitionTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(redirect_stdout(io.StringIO()))
        for name, value in [('require_comfy_safe', 'offline'), ('do_release', True),
                            ('start_comfy_exclusive', True), ('ollama_clear', True),
                            ('stop_comfy_if_idle', True), ('do_recall', True)]:
            setattr(self, name, self.stack.enter_context(patch.object(render, name, return_value=value)))
        d = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(coord, 'LOCK_FILE', Path(d) / 'gpu.lock'))
        self.stack.enter_context(patch.object(coord, 'TICKET_FILE', Path(d) / 'ticket'))
        self.stack.enter_context(patch.object(handoff, 'STATE_FILE', Path(d) / 'handoff.json'))
        self.stack.enter_context(patch.object(handoff, '_recover', return_value='unsafe_state_for_recovery'))

    def test_manual_and_automatic_operations_share_admission(self):
        with console.gpu_session():
            generate = Mock()
            self.assertEqual(render.run_render(generate)[1], 6)
        self.do_release.assert_not_called()
        generate.assert_not_called()

    def test_no_switch_when_comfy_busy_or_unknown(self):
        self.require_comfy_safe.side_effect = coord.GpuBusy('unknown')
        generate = Mock()
        self.assertEqual(render.run_render(generate)[1], 6)
        self.do_release.assert_not_called()
        generate.assert_not_called()

    def test_release_failure_never_starts_comfy(self):
        self.do_release.return_value = False
        self.assertEqual(render.run_render(Mock())[1], 6)
        self.start_comfy_exclusive.assert_not_called()
        self.do_recall.assert_not_called()

    def test_timeout_never_recalls(self):
        self.assertEqual(render.run_render(Mock(side_effect=SystemExit(4)))[1], 4)
        self.stop_comfy_if_idle.assert_not_called()
        self.do_recall.assert_not_called()

    def test_stop_must_be_verified_before_recall(self):
        self.stop_comfy_if_idle.return_value = False
        self.assertEqual(render.run_render(lambda: 'artifact'), (None, 6))
        self.do_recall.assert_not_called()

    def test_success_releases_generates_stops_and_recalls_in_order(self):
        events = Mock()
        events.attach_mock(self.do_release, 'release')
        events.attach_mock(self.start_comfy_exclusive, 'start')
        events.attach_mock(self.ollama_clear, 'clear')
        events.attach_mock(self.stop_comfy_if_idle, 'stop')
        events.attach_mock(self.do_recall, 'recall')
        events.generate.return_value = 'artifact'
        self.assertEqual(render.run_render(events.generate), ('artifact', 0))
        self.assertEqual([call[0] for call in events.mock_calls],
                         ['release', 'start', 'generate', 'clear', 'stop', 'recall'])

    def test_legacy_manual_path_cannot_bypass_guard(self):
        generate = Mock()
        self.assertEqual(render.run_render(generate, scheduled=False)[1], 6)
        self.do_release.assert_not_called()
        generate.assert_not_called()


class ConservativeGuardTests(unittest.TestCase):
    def test_overlap_warns_without_mutation(self):
        with patch.object(console, 'do_release') as release, \
                patch.object(console, 'do_recall') as recall, \
                patch.object(console, 'stop_comfy_if_idle') as stop:
            status = dict(console.empty_status(), ollama_models=['qwen'],
                          comfyui=True, comfy_state='busy')
            self.assertEqual(console.guard_alert(status)['code'], 'possible_vram_overlap')
            for callback in (release, recall, stop):
                callback.assert_not_called()

    def test_other_ollama_model_is_not_unloaded(self):
        with patch.object(comfy_interlock, 'require_managed_guard'), \
                patch.object(scheduler, 'ollama_loaded_models', return_value=['other:latest']), \
                patch.object(scheduler, '_set_residence') as set_residence, \
                redirect_stderr(io.StringIO()):
            self.assertFalse(scheduler.do_release())
            set_residence.assert_not_called()

    def test_manual_qwen_refuses_busy_or_unknown_queue(self):
        with patch.object(console, 'comfy_state', side_effect=['busy', 'unknown']), \
                patch.object(console, 'stop_comfy_if_idle') as stop, \
                patch.object(console, 'do_recall') as recall:
            for expected in (409, 503):
                with self.assertRaises(console.SwitchError) as error:
                    console.switch_to_qwen(Mock())
                self.assertEqual(error.exception.http_status, expected)
            stop.assert_not_called()
            recall.assert_not_called()
