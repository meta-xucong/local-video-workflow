"""Shared image/video transaction; caller design work happens before admission."""
from gpu_coordination import (GpuBusy, ensure_comfy_started, gpu_session,
                              require_comfy_safe, stop_comfy_if_idle)
from vram_scheduler import do_recall, do_release, ollama_clear


def check_submit():
    """Recheck near POST /prompt, after any workflow conversion or uploads."""
    if require_comfy_safe() != 'idle' or not ollama_clear():
        raise GpuBusy('提交前状态已变化，未提交生成')


def run_render(generate, *, scheduled=True, require_ready=False):
    """Return (result, exit code); hold admission across submit, wait and recovery."""
    try:
        with gpu_session():
            state = require_comfy_safe()
            if (require_ready or not scheduled) and state != 'idle':
                print('❌ ComfyUI 尚未就绪')
                return None, 2
            if not scheduled:
                if not ollama_clear():
                    return None, 6
                return generate(), 0
            if not do_release():
                print('❌ 未确认 Ollama 已释放显存；未启动生成')
                return None, 1
            result, code, can_restore = None, 2, True
            try:
                if not ensure_comfy_started():
                    print('❌ 未确认 ComfyUI 就绪；未提交生成')
                elif not ollama_clear():
                    print('❌ Ollama 状态已变化；未提交生成')
                    code, can_restore = 6, False
                else:
                    # Unknown submit outcome, local timeout or interrupted polling is not
                    # evidence that the server-side job has ended.
                    can_restore = False
                    try:
                        result = generate()
                    except SystemExit as exc:
                        code = exc.code if isinstance(exc.code, int) else 1
                        can_restore = code in (0, 1, 2)
                    else:
                        code, can_restore = 0, True
            finally:
                if not can_restore or not stop_comfy_if_idle() or not do_recall():
                    print('⚠️ 未安全回召 Qwen4；保留现场，请检查控制台和 ComfyUI 队列')
                    code = code or 5
            return result, code
    except (GpuBusy, OSError) as exc:
        print(f'❌ GPU 操作未完成: {exc}')
        return None, 6
