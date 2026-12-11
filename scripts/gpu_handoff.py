"""Durable, cross-process GPU handoff state and conservative recovery policy.

State is diagnostic, never a lease. The kernel GPU lock remains authoritative.
Recovery is allowed only if the caller knows no workflow was submitted (or its
submission completed), and ComfyUI/Ollama/GPU checks all positively permit it.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
import time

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


def read_status():
    try:
        state = json.loads(STATE_FILE.read_text(encoding='utf-8'))
        phases = ('releasing', 'starting', 'preparing', 'generating', 'terminal',
                  'between_stages', 'recalling', 'failed', 'finished')
        fields = ('target', 'source', 'failure', 'outcome', 'updated_at')
        if (not isinstance(state, dict) or state.get('phase') not in phases
                or any(state[key] is not None and not isinstance(state[key], str) for key in fields)):
            raise ValueError('invalid GPU handoff state')
        updated = float(state['updated_epoch'])
        if not math.isfinite(updated):
            raise ValueError('invalid GPU handoff timestamp')
        state['age_seconds'] = max(0, round(time.time() - updated, 1))
        state['stale'] = state['age_seconds'] > STALE_AFTER
        return state
    except FileNotFoundError:
        return {'phase': 'idle', 'target': None, 'source': None,
                'failure': None, 'outcome': None, 'updated_at': None,
                'age_seconds': None, 'stale': False}
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        return {'phase': 'unknown', 'target': None, 'source': None,
                'failure': 'state_unreadable', 'outcome': type(exc).__name__,
                'updated_at': None, 'age_seconds': None, 'stale': True}


_active = ContextVar('gpu_handoff_tracker', default=None)


def active_tracker():
    return _active.get()


def mark_submission_started():
    tracker = _active.get()
    if tracker is None:
        from gpu_coordination import GpuBusy
        raise GpuBusy('提交前必须启用 GPU 事务记录')
    tracker.mark_submission_started()


def mark_submission_terminal():
    tracker = _active.get()
    if tracker is not None:
        tracker.mark_submission_terminal()


class Tracker:
    def __init__(self, source, target):
        self.source, self.target = source, target
        self.recovery_allowed = False
        self.submission_started = False
        self.submission_terminal = False
        self.submission_count = 0
        self.finished = False
        self.failed = False

    def set(self, phase):
        _write({'phase': phase, 'target': self.target, 'source': self.source,
                'failure': None, 'outcome': None, 'updated_at': _now(),
                'updated_epoch': time.time()})

    def mark_submission_started(self):
        if self.failed or self.finished or (self.submission_started and not self.submission_terminal):
            raise RuntimeError('Invalid GPU submission transition')
        self.set('generating')
        self.submission_started = True
        self.submission_terminal = False
        self.submission_count += 1

    def mark_submission_terminal(self):
        if not self.submission_started or self.submission_terminal:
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
        _write({'phase': 'failed', 'target': self.target, 'source': self.source,
                'failure': str(code)[:160], 'outcome': str(outcome)[:500],
                'updated_at': _now(), 'updated_epoch': time.time()})

    def finish(self):
        self.finished = True
        _write({'phase': 'finished', 'target': self.target, 'source': self.source,
                'failure': None, 'outcome': 'complete', 'updated_at': _now(),
                'updated_epoch': time.time()})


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


def require_reconciled_submission():
    """Refuse a fresh operation while the previous POST outcome is unverified."""
    from gpu_coordination import GpuBusy, comfy_state, other_comfy_processes_present

    tracker = active_tracker()
    if tracker and tracker.submission_started and not tracker.submission_terminal:
        raise GpuBusy('当前 GPU 任务的提交结果还未确认')
    state = read_status()
    if state['phase'] == 'unknown':
        raise GpuBusy('无法读取 GPU 事务记录，先检查控制台与状态文件')
    if state['phase'] == 'generating' or state['outcome'] == 'submission_unknown':
        # Exiting the process removes the only place an in-flight POST can still enqueue.
        if comfy_state() != 'offline' or other_comfy_processes_present() is not False:
            raise GpuBusy('上次提交结果未确认，请先核对 ComfyUI 状态和任务记录')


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
        if ((tracker.submission_started and not tracker.submission_terminal)
                or persisted['phase'] in ('generating', 'unknown')
                or persisted['outcome'] == 'submission_unknown'):
            outcome = 'submission_unknown'
        elif tracker.recovery_allowed:
            try:
                outcome = _recover(tracker)
            except Exception:
                outcome = 'recovery_error'
        else:
            outcome = 'recovery_not_permitted'
        tracker.fail(getattr(exc, 'code', type(exc).__name__), outcome)
        raise
    else:
        persisted = read_status()
        if (persisted['phase'] in ('generating', 'unknown')
                or persisted['outcome'] == 'submission_unknown'):
            from gpu_coordination import GpuBusy
            tracker.fail('unverified_submission', 'submission_unknown')
            raise GpuBusy('提交状态未确认，保留现场')
        if not tracker.finished and not tracker.failed:
            tracker.finish()
    finally:
        _active.reset(token)
