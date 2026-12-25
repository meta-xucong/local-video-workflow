"""Durable, cross-process GPU handoff state and conservative recovery policy.

State is diagnostic, never a lease. The kernel GPU lock remains authoritative.
Recovery is allowed only if the caller knows no workflow was submitted (or its
submission completed), and ComfyUI/Ollama/GPU checks all positively permit it.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import tempfile
import time
from uuid import UUID

STATE_FILE = Path.home() / '.dsh' / 'local-video-gpu-state.json'
STALE_AFTER = 15


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _write(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=STATE_FILE.name + '.', suffix='.tmp', dir=STATE_FILE.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(state, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(5):
            try:
                os.replace(temp_name, STATE_FILE)
                break
            except PermissionError as exc:
                # Windows readers may briefly omit FILE_SHARE_DELETE. Retry only
                # the metadata swap; never repeat the GPU mutation itself.
                if getattr(exc, 'winerror', None) not in (5, 32, 33) or attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _valid_prompt_id(value):
    try:
        return isinstance(value, str) and len(value) == 36 and str(UUID(value)) == value
    except ValueError:
        return False


def read_status():
    try:
        state = json.loads(STATE_FILE.read_text(encoding='utf-8'))
        phases = ('releasing', 'starting', 'preparing', 'generating', 'terminal',
                  'between_stages', 'recalling', 'failed', 'finished')
        fields = ('target', 'source', 'failure', 'outcome', 'updated_at')
        if (not isinstance(state, dict) or state.get('phase') not in phases
                or any(state[key] is not None and not isinstance(state[key], str) for key in fields)):
            raise ValueError('invalid GPU handoff state')
        prompt_id = state.setdefault('prompt_id', None)
        if prompt_id is not None and not _valid_prompt_id(prompt_id):
            raise ValueError('invalid GPU handoff prompt ID')
        updated = float(state['updated_epoch'])
        if not math.isfinite(updated):
            raise ValueError('invalid GPU handoff timestamp')
        state['age_seconds'] = max(0, round(time.time() - updated, 1))
        state['stale'] = state['age_seconds'] > STALE_AFTER
        return state
    except FileNotFoundError:
        return {'phase': 'idle', 'target': None, 'source': None, 'prompt_id': None,
                'failure': None, 'outcome': None, 'updated_at': None,
                'age_seconds': None, 'stale': False}
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        return {'phase': 'unknown', 'target': None, 'source': None, 'prompt_id': None,
                'failure': 'state_unreadable', 'outcome': type(exc).__name__,
                'updated_at': None, 'age_seconds': None, 'stale': True}


_active = ContextVar('gpu_handoff_tracker', default=None)


def active_tracker():
    return _active.get()


def mark_submission_started(prompt_id=None):
    tracker = _active.get()
    if tracker is None:
        from gpu_coordination import GpuBusy
        raise GpuBusy('提交前必须启用 GPU 事务记录')
    tracker.mark_submission_started(prompt_id)


def confirmed_admission_rejection(status, detail):
    """Only recognize the guarded server's pre-enqueue validation response."""
    error = detail.get('error') if isinstance(detail, dict) else None
    return (status == 400 and isinstance(error, dict)
            and error.get('type') == 'prompt_outputs_failed_validation'
            and isinstance(error.get('message'), str)
            and isinstance(detail.get('node_errors'), dict)
            and 'prompt_id' not in detail and 'number' not in detail)


def mark_submission_terminal(prompt_id=None):
    tracker = _active.get()
    if tracker is not None:
        tracker.mark_submission_terminal(prompt_id)


class Tracker:
    def __init__(self, source, target):
        self.source, self.target = source, target
        self.recovery_allowed = False
        self.submission_started = False
        self.submission_terminal = False
        self.submission_count = 0
        self.prompt_id = None
        self.finished = False
        self.failed = False

    def set(self, phase):
        self._record(phase)

    def _record(self, phase, failure=None, outcome=None):
        _write({'phase': phase, 'target': self.target, 'source': self.source,
                'prompt_id': self.prompt_id, 'failure': failure, 'outcome': outcome,
                'updated_at': _now(), 'updated_epoch': time.time()})

    def mark_submission_started(self, prompt_id=None):
        if self.failed or self.finished or (self.submission_started and not self.submission_terminal):
            raise RuntimeError('Invalid GPU submission transition')
        if prompt_id is not None and not _valid_prompt_id(prompt_id):
            raise ValueError('Invalid ComfyUI prompt ID')
        previous_id = self.prompt_id
        self.prompt_id = prompt_id
        try:
            self.set('generating')
        except BaseException:
            self.prompt_id = previous_id
            raise
        self.submission_started = True
        self.submission_terminal = False
        self.submission_count += 1

    def mark_submission_terminal(self, prompt_id=None):
        if not self.submission_started or self.submission_terminal or prompt_id != self.prompt_id:
            raise RuntimeError('Invalid GPU terminal acknowledgement transition')
        self.set('terminal')
        self.submission_terminal = True

    def disallow_recovery(self):
        self.recovery_allowed = False

    def allow_recovery(self):
        if self.submission_started:
            raise RuntimeError('Recovery is disabled after submission begins')
        self.recovery_allowed = True

    def fail(self, code, outcome):
        self.failed = True
        self._record('failed', str(code)[:160], str(outcome)[:500])

    def finish(self):
        self._record('finished', outcome='complete')
        self.finished = True


def _recover(tracker):
    from gpu_coordination import (TICKET_FILE, comfy_state, other_comfy_processes_present,
                                  stop_comfy_if_idle)
    from vram_scheduler import do_recall

    # A ticket might still be on disk after a failed pre-POST handoff.
    TICKET_FILE.unlink(missing_ok=True)
    state = comfy_state()
    if state == 'idle' and not stop_comfy_if_idle():
        return 'unsafe_state_for_recovery'
    if comfy_state() != 'offline' or other_comfy_processes_present() is not False:
        return 'unsafe_state_for_recovery'
    tracker.set('recalling')
    # do_recall independently checks the service and refuses foreign models.
    return 'qwen4_restored' if do_recall(keep='2h') else 'recall_failed'


def _submission_unverified(state):
    return state['phase'] == 'generating' or state['outcome'] == 'submission_unknown'


def terminal_history_result(history, prompt_id):
    if not isinstance(history, dict):
        return None
    entry = history.get(prompt_id)
    status = entry.get('status') if isinstance(entry, dict) else None
    if not isinstance(status, dict):
        return None
    if status.get('status_str') == 'success' and status.get('completed') is True:
        return 'success'
    # ComfyUI records interrupted/failed executions as error, completed=False.
    if status.get('status_str') == 'error' and status.get('completed') is False:
        return 'error'
    return None


def reconcile_submission(expected_prompt_id=None):
    """Journal positive evidence under GPU admission without changing services."""
    from gpu_coordination import GpuBusy, gpu_submission_fence

    if active_tracker() is not None:
        raise GpuBusy('对账必须在独立持有 GPU 锁时执行')
    with gpu_submission_fence():
        return _reconcile_submission(expected_prompt_id)


def _reconcile_submission(expected_prompt_id):
    from comfy_interlock import managed_workers
    from gpu_coordination import (COMFY_URL, GpuBusy, comfy_state,
                                  other_comfy_processes_present, read_json)

    state = read_status()
    if state['phase'] == 'unknown':
        raise GpuBusy('无法读取 GPU 事务记录，不能对账')
    prompt_id = state['prompt_id']
    if expected_prompt_id is not None and (not _valid_prompt_id(expected_prompt_id)
                                           or expected_prompt_id != prompt_id):
        raise GpuBusy('prompt_id 与当前 GPU 事务记录不匹配')
    if not _submission_unverified(state):
        return state

    def without_age(record):
        return {k: v for k, v in record.items() if k not in ('age_seconds', 'stale')}

    comfy = comfy_state()
    if comfy == 'offline' and other_comfy_processes_present() is False:
        outcome = 'comfy_stopped_outcome_unknown'
    elif comfy == 'idle' and prompt_id is not None and (workers := managed_workers()):
        try:
            history = read_json(COMFY_URL, '/history/' + prompt_id)
        except (OSError, HTTPException, ValueError) as exc:
            raise GpuBusy('ComfyUI history 不可读，保留未确认提交记录') from exc
        terminal = terminal_history_result(history, prompt_id)
        if terminal is None:
            raise GpuBusy('没有找到该 prompt_id 的明确终态，保留未确认提交记录')
        if comfy_state() != 'idle' or managed_workers() != workers:
            raise GpuBusy('ComfyUI 队列或受管进程已变化，保留未确认提交记录')
        outcome = 'history_' + terminal
    else:
        raise GpuBusy('无法确认受管 ComfyUI 或缺少 prompt_id，保留未确认提交记录')

    record = without_age(state)
    if without_age(read_status()) != record:
        raise GpuBusy('GPU 事务记录已变化，保留未确认提交记录')
    # Preserve the original failure. History verifies execution state only,
    # so neither success nor failure implies output validation or Qwen recall.
    record.update(phase='failed', outcome=outcome, updated_at=_now(), updated_epoch=time.time())
    _write(record)
    return read_status()


def require_reconciled_submission():
    """Refuse a fresh operation while the previous POST outcome is unverified."""
    from gpu_coordination import GpuBusy, comfy_state, other_comfy_processes_present

    tracker = active_tracker()
    if tracker and tracker.submission_started and not tracker.submission_terminal:
        raise GpuBusy('当前 GPU 任务的提交结果还未确认')
    state = read_status()
    if state['phase'] == 'unknown':
        raise GpuBusy('无法读取 GPU 事务记录，先检查控制台与状态文件')
    if _submission_unverified(state):
        # Keep tracked attempts available for explicit reconciliation. For older
        # unkeyed records, preserve the original verified-offline fallback.
        if (state['prompt_id'] is not None or comfy_state() != 'offline'
                or other_comfy_processes_present() is not False):
            raise GpuBusy('上次提交结果未确认，请先执行 vram_scheduler.py reconcile')


def _record_failure(tracker, exc, outcome):
    try:
        tracker.fail(getattr(exc, 'code', type(exc).__name__), outcome)
    except OSError as write_error:
        exc.add_note(f'GPU failure journal could not be updated: {write_error!r}')


@contextmanager
def tracked_handoff(source, target):
    require_reconciled_submission()
    tracker = Tracker(source, target)
    tracker.set('releasing')
    token = _active.set(tracker)
    try:
        yield tracker
    except BaseException as exc:
        persisted = read_status()
        if persisted['prompt_id'] is not None:
            # An out-of-process stage may have journaled its own prompt.
            tracker.prompt_id = persisted['prompt_id']
        if ((tracker.submission_started and not tracker.submission_terminal)
                or _submission_unverified(persisted) or persisted['phase'] == 'unknown'):
            outcome = 'submission_unknown'
        elif tracker.recovery_allowed:
            try:
                outcome = _recover(tracker)
            except Exception as recovery_error:
                exc.add_note(f'GPU recovery failed: {recovery_error!r}')
                outcome = 'recovery_error'
            except BaseException as interruption:
                exc.add_note(f'GPU recovery interrupted: {interruption!r}')
                outcome = 'recovery_interrupted'
                _record_failure(tracker, exc, outcome)
                raise
        else:
            outcome = 'recovery_not_permitted'
        _record_failure(tracker, exc, outcome)
        raise
    else:
        persisted = read_status()
        if persisted['prompt_id'] is not None:
            tracker.prompt_id = persisted['prompt_id']
        if _submission_unverified(persisted) or persisted['phase'] == 'unknown':
            from gpu_coordination import GpuBusy
            exc = GpuBusy('提交状态未确认，保留现场')
            _record_failure(tracker, exc, 'submission_unknown')
            raise exc
        if not tracker.finished and not tracker.failed:
            tracker.finish()
    finally:
        _active.reset(token)
