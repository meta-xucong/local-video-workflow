"""Exclusive lease for multi-segment image/video chains."""
from contextlib import contextmanager
from gpu_coordination import (GpuBusy, gpu_session, gpu_lock_held_by_current_process,
                              require_comfy_safe, stop_comfy_if_idle, start_comfy_exclusive,
                              gpu_free_mib, other_comfy_processes_present)
from gpu_handoff import active_tracker, require_reconciled_submission, tracked_handoff
from vram_scheduler import (do_release, do_recall, SchedulerError, _recall_keep,
                            _ollama_process_present, _ollama_port_free)


def start_stage():
    """After prior segment teardown, release Ollama and start a fresh ComfyUI."""
    if not gpu_lock_held_by_current_process():
        raise GpuBusy('切换阶段前必须持有 GPU 租约')
    require_reconciled_submission()
    state = require_comfy_safe()
    if state == 'idle' and not stop_comfy_if_idle():
        raise SchedulerError('新 stage 前 ComfyUI idle 状态无法确认卸载')
    if require_comfy_safe() != 'offline':
        raise SchedulerError('新 stage 前 ComfyUI 未确认离线')
    tx = active_tracker()
    if tx is not None:
        tx.set('releasing')
    if not do_release():
        raise SchedulerError('未确认旧模型已卸载；拒绝启动下一个 stage')
    if tx is not None:
        tx.set('starting')
    if not start_comfy_exclusive():
        raise SchedulerError('未确认 ComfyUI 独占就绪')
    if tx is not None:
        tx.set('preparing')


def finish_stage():
    """Stop one stage after its terminal output and verify VRAM release."""
    if not gpu_lock_held_by_current_process():
        raise GpuBusy('切换阶段前必须持有 GPU 租约')
    require_reconciled_submission()
    state = require_comfy_safe()
    if state not in ('idle', 'offline'):
        raise SchedulerError(f'stage 结束时 ComfyUI 状态 {state}；保留现场')
    if state == 'idle' and not stop_comfy_if_idle():
        raise SchedulerError('stage 后 ComfyUI 模型/显存卸载未确认')
    if (require_comfy_safe() != 'offline'
            or other_comfy_processes_present() is not False):
        raise SchedulerError('stage 后 ComfyUI 未确认离线')
    free = gpu_free_mib()
    if free is None or free < 27000:
        raise SchedulerError('stage 后物理显存释放未确认')


@contextmanager
def chain_session():
    """Hold shared OS lock for full chain; restore Qwen only after safe teardown."""
    with gpu_session():
        _recall_keep(None)
        state = require_comfy_safe()
        if state not in ('idle', 'offline'):
            raise SchedulerError(f'ComfyUI 状态 {state}，拒绝开始 GPU 链')
        with tracked_handoff(source='chain', target='comfyui') as tx:
            if state == 'idle' and not stop_comfy_if_idle():
                raise SchedulerError('无法确认现有 ComfyUI 模型卸载和显存释放')
            if (require_comfy_safe() != 'offline'
                    or other_comfy_processes_present() is not False):
                raise SchedulerError('ComfyUI 未确认离线，拒绝开始 GPU 链')
            tx.allow_recovery()
            if not do_release():
                raise SchedulerError('无法确认 Ollama 模型和服务均已卸载')
            tx.disallow_recovery()
            tx.set('starting')
            yield

            finish_stage()
            if not _ollama_port_free() or _ollama_process_present() is not False:
                raise SchedulerError('链结束时 Ollama 状态未确认；保留现场')
            tx.set('recalling')
            if not do_recall():
                raise SchedulerError('链结束时 Qwen4 回召未确认')
