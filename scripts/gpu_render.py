"""Shared image/video GPU transaction."""
from gpu_coordination import (GpuBusy, gpu_lock_held_by_current_process,
                              gpu_session, gpu_submission_fence, require_comfy_safe, require_exclusive_gpu,
                              start_comfy_exclusive, stop_comfy_if_idle)
from gpu_handoff import active_tracker, require_reconciled_submission, tracked_handoff
from vram_scheduler import (SchedulerError, _recall_keep, do_recall, do_release, ollama_clear,
                            _ollama_process_present)


def check_submit(*, minimum_free_mib=27_000):
    """Recheck after conversion/uploads, immediately before POST /prompt."""
    from comfy_interlock import managed_listener
    from vram_scheduler import _ollama_port_free, ollama_loaded_models
    if (not gpu_lock_held_by_current_process()
            or require_comfy_safe() != 'idle' or not managed_listener()
            or _ollama_process_present() is not False or _ollama_port_free()
            or ollama_loaded_models() is not None or not require_exclusive_gpu(minimum_free_mib)):
        raise GpuBusy('提交前互斥条件未满足，未提交生成')


def _generate_tracked(generate, tx, tracks_submission):
    if not tracks_submission:
        # The callback may submit as soon as it starts.
        tx.mark_submission_started()
        result = generate()
        tx.mark_submission_terminal()
        return result

    previous_submission = tx.submission_count
    tx.set('preparing')
    result = generate()
    if tx.submission_count == previous_submission or not tx.submission_terminal:
        tx.disallow_recovery()
        raise GpuBusy('未确认生成任务终止；保留现场')
    return result


def run_render(generate, *, scheduled=True, require_ready=False, hold_gpu=False,
               tracks_submission=False):
    """Hold GPU admission until generation and verified cleanup finish.

    With tracks_submission=True, generate records the actual submission attempt
    and verified terminal outcome with the gpu_handoff hooks.
    """
    try:
        if not scheduled:
            raise GpuBusy('严格互斥模式禁止 --no-scheduler（旧 1.0 手动模式已停用）')
        if not hold_gpu:
            _recall_keep(None)
        if hold_gpu:
            with gpu_submission_fence():
                if (require_comfy_safe() != 'idle' or _ollama_process_present() is not False
                        or not require_exclusive_gpu()):
                    raise GpuBusy('长链子任务的 GPU 前置条件/三模型互斥不满足')
                tx = active_tracker()
                if tx is not None:
                    require_reconciled_submission()
                    return _generate_tracked(generate, tx, tracks_submission), 0
                with tracked_handoff(source='renderer-stage', target='comfyui') as tx:
                    return _generate_tracked(generate, tx, tracks_submission), 0
        with gpu_session():
            state = require_comfy_safe()
            if state not in ('idle', 'offline'):
                raise GpuBusy(f'ComfyUI 队列繁忙或状态未知 ({state})，未执行切换')
            if require_ready and state != 'idle':
                print('❌ ComfyUI 尚未就绪')
                return None, 2
            with tracked_handoff(source='renderer', target='comfyui') as tx:
                if state == 'idle' and not stop_comfy_if_idle():
                    raise GpuBusy('未确认旧 ComfyUI 模型卸载及显存释放')
                tx.allow_recovery()
                if not do_release():
                    raise GpuBusy('未确认旧模型卸载；未提交生成')
                tx.set('starting')
                if not start_comfy_exclusive():
                    raise GpuBusy('未确认新实例就绪；未提交生成')

                result = _generate_tracked(generate, tx, tracks_submission)
                tx.disallow_recovery()
                if not ollama_clear():
                    raise GpuBusy('渲染后检测到 Ollama 状态冲突；请检查 GPU 状态')
                tx.set('recalling')
                if not stop_comfy_if_idle() or not do_recall():
                    raise GpuBusy('未确认 ComfyUI 已释放显存并安全回召，停止后续任务')
            return result, 0
    except SystemExit as exc:
        print('❌ 渲染未完成；请检查控制台和 ComfyUI 队列')
        code = exc.code if type(exc.code) is int and exc.code else 1
        return None, code
    except SchedulerError as exc:
        print(f'❌ GPU 操作未完成: {exc}')
        return None, exc.code
    except (GpuBusy, OSError) as exc:
        print(f'❌ GPU 操作未完成: {exc}')
        return None, 6
