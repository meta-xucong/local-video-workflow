# -*- coding: utf-8 -*-
"""
GPU 模式切换控制台 (localhost:8199)。后台仅观察和告警，不操作服务或模型。

手动切换与调度器共用 GPU 锁；ComfyUI 队列繁忙或状态未知时拒绝切换。
  Qwen 模式          = 验证 ComfyUI 已停止 -> 手动加载 Ollama 模型 (keep_alive 2h)
  H3 / Qwen-Image    = 停止 Ollama -> 启动独占 ComfyUI -> 运行对应模型工作流
  手动排队            = 验证已切换实例 -> 提交并跟踪至终态

路由:
  GET  /                    控制台页面
  GET  /api/status          JSON: 模式/服务健康/显存/队列/GPU 锁/共享事务
  GET  /api/switch/log      JSON: 切换日志 (最近 20 条)
  POST /api/switch/qwen     切到 Qwen 模式 (同步, 约 40-60s)
  POST /api/switch/comfyui  切到 MiniMax H3 并实际预热 (同步)
  POST /api/switch/qwenimage 切到 Qwen-Image 2.1 并实际预热 (同步)
  POST /api/manual/prompt    手动排队并跟踪终态
"""
import collections
import json
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from gpu_coordination import (
    COMFY_URL, OLLAMA_URL, GpuBusy, comfy_snapshot, comfy_state,
    gpu_lock_status, gpu_session, other_comfy_processes_present,
    start_comfy_exclusive, stop_comfy_if_idle,
)
from gpu_handoff import read_status, tracked_handoff
from vram_scheduler import (
    OLLAMA_MODEL, ComfyAdmissionError, SchedulerError, _submit, do_recall,
    do_release, ollama_loaded_models, _wait_prompt,
)
from comfy_interlock import managed_workers

PORT = 8199
_comfy_origin = urlsplit(COMFY_URL)
MANUAL_ORIGIN = f'{_comfy_origin.scheme}://{_comfy_origin.netloc}'
MANUAL_MODELS = {'h3': 'MiniMax H3', 'qwenimage': 'Qwen-Image 2.1'}
_manual_session = None
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: 防止每次 nvidia-smi 调用弹出终端窗口

_switch_lock = threading.Lock()  # 界面指示；跨进程互斥由 gpu_session 负责
_status_lock = threading.Lock()
_log_lock = threading.Lock()
_switch_log = collections.deque(maxlen=20)  # [(ts, level, text), ...]


def log(level, text):
    with _log_lock:
        _switch_log.append((time.time(), level, text))


def slog(text):
    log('info', text)


def slerr(text):
    log('error', text)

def http_json(url, payload=None, timeout=5):
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))

def gpu_memory_mib():
    try:
        result = subprocess.run(['nvidia-smi', '--query-gpu=memory.used,memory.total,memory.free',
                                 '--format=csv,noheader,nounits'],
                                capture_output=True, timeout=10, check=True,
                                creationflags=NO_WINDOW)
        used, total, free = map(int, result.stdout.decode().splitlines()[0].split(','))
        if total > 0 and 0 <= used <= total and 0 <= free <= total:
            return used, total, free
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        pass
    return None, None, None


# /history 只表示最近执行记录，不能确认 ComfyUI 模型仍驻留显存。
_H3_UNETS = ('minimax_h3_fl2va', 'minimax_h3_ref2va')
_QWENIMG_UNETS = ('qwen_image',)

def _classify_model(unet_name):
    """把 UNet 文件名归类成 h3 / qwenimage / 其他"""
    n = unet_name.lower() if isinstance(unet_name, str) else ''
    if any(k in n for k in _H3_UNETS):
        return 'h3'
    if any(k in n for k in _QWENIMG_UNETS):
        return 'qwenimage'
    return 'other'

def comfy_history():
    """提取 ComfyUI 最近一次工作流使用的模型；不推断显存驻留。"""
    out = {'model': None, 'unet': None, 'clip': None, 'vae': None,
           'lora': None, 'last_run': None, 'status': None}
    try:
        hist = http_json(COMFY_URL + '/history?max_items=1', timeout=3)
    except Exception:
        return out
    if not isinstance(hist, dict) or not hist:
        return out
    # history 是 {prompt_id: entry} 字典, 取 create_time 最新的一条
    import re as _re
    entry, best = None, -1
    for pid, e in hist.items():
        try:
            m = _re.search(r'"create_time":\s*(\d+)', json.dumps(e))
            ct = int(m.group(1)) if m else 0
        except Exception:
            ct = 0
        if ct >= best:
            best, entry = ct, e
    if not isinstance(entry, dict):
        return out
    prompt = entry.get('prompt')
    nodes = prompt[2] if isinstance(prompt, list) and len(prompt) > 2 else None
    for node in (nodes.values() if isinstance(nodes, dict) else ()):
        if not isinstance(node, dict):
            continue
        inputs = node.get('inputs')
        if not isinstance(inputs, dict):
            continue
        ct = node.get('class_type', '')
        if ct == 'UNETLoader':
            out['unet'] = inputs.get('unet_name')
        elif ct == 'CLIPLoader':
            out['clip'] = inputs.get('clip_name')
        elif ct == 'VAELoader':
            out['vae'] = inputs.get('vae_name')
        elif ct in ('LoraLoaderModelOnly', 'LoraLoader'):
            out['lora'] = inputs.get('lora_name')
    if out['unet']:
        out['model'] = _classify_model(out['unet'])
    st = entry.get('status')
    out['status'] = st.get('status_str') if isinstance(st, dict) else None
    try:
        m = _re.search(r'"create_time":\s*(\d+)', json.dumps(entry))
        if m:
            out['last_run'] = time.strftime('%m-%d %H:%M',
                                            time.localtime(int(m.group(1)) / 1000))
    except Exception:
        pass
    return out

def model_name(name):
    return name.removesuffix(':latest')


def empty_status():
    return {'ollama': None, 'qwen_loaded': None, 'ollama_models': None,
            'comfyui': None, 'comfyui_ready': None, 'comfy_state': 'unknown',
            'gpu_used': None, 'gpu_total': None, 'gpu_free': None,
            'queue': None, 'comfy_loaded': None, 'mode': 'unknown', 'guard': None}


def guard_alert(st):
    """根据观察生成提示；从不获取 GPU 锁或修改服务、模型。"""
    if st['ollama_models'] is None and st['ollama'] is not False:
        text = '无法确认 Ollama 模型驻留状态（/api/ps 不可用或返回异常）。'
        if st['comfyui'] is not False:
            text += ' 无法排除与 ComfyUI 的显存占用冲突。'
        return {'code': 'ollama_models_unknown', 'level': 'warning', 'message': text}
    if not st['ollama_models'] or st['comfyui'] is False:
        return None
    if st['comfyui'] is None:
        text = '检测到 Ollama 模型驻留，但 ComfyUI 状态及队列无法确认。'
        code = 'comfy_unknown'
    else:
        queue = '有运行或排队任务' if st['comfy_state'] == 'busy' else '当前无运行或排队任务'
        text = f'Ollama 有模型驻留，ComfyUI 可达且{queue}；ComfyUI 显存驻留未核实。'
        code = 'possible_vram_overlap'
    return {'code': code, 'level': 'warning', 'message': text + ' 守卫仅告警，不会自动切换。'}


def get_status():
    st = empty_status()
    try:
        names = ollama_loaded_models(timeout=3)
        if names is None:
            st['ollama'] = False
        else:
            st.update(ollama=True, ollama_models=names,
                      qwen_loaded=any(model_name(n) == model_name(OLLAMA_MODEL) for n in names))
    except SchedulerError:
        # 一般 API 失败不等于离线或已卸载。
        if ollama_version_ok():
            st['ollama'] = True

    state, queue = comfy_snapshot()
    st['comfy_state'], st['queue'] = state, queue
    if state in ('idle', 'busy'):
        st['comfyui'] = st['comfyui_ready'] = True  # /queue API 可用；不代表加载模型完毕
        st['comfy_loaded'] = comfy_history()  # 旧字段名；内容仅代表历史记录
    elif state == 'offline':
        st['comfyui'] = st['comfyui_ready'] = False

    if st['comfyui'] and st['ollama_models']:
        st['mode'] = 'overlap'
    elif st['comfyui'] and (st['ollama'] is False or st['ollama_models'] == []):
        st['mode'] = 'comfyui'
    elif st['comfyui'] is False:
        if st['qwen_loaded']:
            st['mode'] = 'qwen'
        elif st['ollama_models']:
            st['mode'] = 'ollama'
        elif st['ollama_models'] == []:
            st['mode'] = 'ollama_idle'
        elif st['ollama'] is False:
            st['mode'] = 'idle'

    st['gpu_used'], st['gpu_total'], st['gpu_free'] = gpu_memory_mib()
    st['guard'] = guard_alert(st)
    return st


def ollama_version_ok():
    try:
        version = http_json(OLLAMA_URL + '/api/version', timeout=3)
        return isinstance(version.get('version'), str)
    except Exception:
        return False


# HTTP 状态只读缓存；网络探测由后台线程执行。
_poll = {'st': None, 'ts': None, 'generation': 0, 'refreshing': False}
_poll_wakeup = threading.Event()
POLL_INTERVAL = 3


def invalidate_status():
    with _status_lock:
        _poll.update(refreshing=True, generation=_poll['generation'] + 1)
    _poll_wakeup.set()


def _poll_loop():
    last_alert = None
    while True:
        try:
            _poll_wakeup.clear()
            with _status_lock:
                generation = _poll['generation']
            sampled_at = time.monotonic()
            st = get_status()
            with _status_lock:
                valid = generation == _poll['generation']
                if valid:
                    _poll.update(st=st, ts=sampled_at, refreshing=False)
            if valid:
                alert = st['guard']
                key = (alert['code'], st['comfy_state']) if alert else None
                if alert and key != last_alert:
                    log(alert['level'], alert['message'])
                last_alert = key
        except Exception as e:
            slerr('状态探测失败: ' + str(e)[:200])
        _poll_wakeup.wait(POLL_INTERVAL)


ACTIVE_PHASES = ('releasing', 'starting', 'preparing', 'generating', 'terminal', 'between_stages', 'recalling')
HANDOFF_FIELDS = ('phase', 'target', 'failure', 'outcome', 'updated_at', 'source',
                  'age_seconds', 'stale', 'prompt_id')


def reconciliation_hint(handoff):
    prompt_id = handoff.get('prompt_id')
    arg = f' --prompt-id {prompt_id}' if prompt_id else ''
    return f'请先运行 vram_scheduler.py reconcile{arg} 核对上次提交，再切换。'


def handoff_state(phase, lock):
    if phase == 'failed':
        return 'failed'
    if phase in ACTIVE_PHASES:
        # The lock, rather than the age of the record, tells us whether work still holds it.
        return {'busy': 'active', 'free': 'failed'}.get(lock, 'unknown')
    if phase in ('idle', 'finished'):
        return {'busy': 'active', 'free': 'idle'}.get(lock, 'unknown')
    return 'unknown'


def submission_unresolved(handoff):
    return handoff.get('phase') == 'generating' or handoff.get('outcome') == 'submission_unknown'


def switch_block_reason(st):
    """UI advisory only; POST always uses a fresh admission check under the lock."""
    if st['switching']:
        return 'switching'
    if st['gpu_lock'] != 'free':
        return 'gpu_busy' if st['gpu_lock'] == 'busy' else 'gpu_lock_unknown'
    if st['handoff']['phase'] == 'unknown':
        return 'handoff_unknown'
    if submission_unresolved(st['handoff']):
        return 'submission_unknown'
    if st['stale']:
        return 'status_stale'
    if st['comfy_state'] == 'busy':
        return 'comfy_busy'
    if st['comfy_state'] not in ('idle', 'offline'):
        return 'comfy_unknown'
    if st['ollama'] is not False and st['ollama_models'] is None:
        return 'ollama_models_unknown'
    return None


def status_json():
    with _status_lock:
        st, ts, refreshing = _poll['st'], _poll['ts'], _poll['refreshing']
    st = dict(st) if st is not None else empty_status()
    st['age'] = round(time.monotonic() - ts, 1) if ts is not None else None
    st['stale'] = refreshing or ts is None or st['age'] > 15
    st['switching'] = _switch_lock.locked()

    # Read live coordination state even when the background service snapshot is stale.
    shared = read_status()
    lock = gpu_lock_status()
    if shared.get('phase') in ACTIVE_PHASES and lock == 'free':
        # The handoff may have completed while the lock was being observed.
        latest = read_status()
        if latest.get('phase') in ACTIVE_PHASES:
            lock = gpu_lock_status()
        shared = latest
    handoff = {field: shared.get(field) for field in HANDOFF_FIELDS}
    st.update(handoff=handoff, gpu_lock=lock, handoff_state=handoff_state(handoff['phase'], lock))
    st['switch_block_reason'] = switch_block_reason(st)
    if submission_unresolved(handoff):
        st['switch_recovery_hint'] = reconciliation_hint(handoff)
    return st


# ---------- 切换动作 ----------

class SwitchError(Exception):
    def __init__(self, code, message, http_status=502):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def require_safe_comfy():
    state = comfy_state()
    if state == 'busy':
        raise SwitchError('comfy_busy', 'ComfyUI 有运行或排队任务；未切换。', 409)
    if state not in ('idle', 'offline'):
        raise SwitchError('comfy_unknown', '无法确认 ComfyUI 队列状态；未切换。', 503)
    return state


def switch_to_qwen(handoff):
    global _manual_session
    _manual_session = None
    state = require_safe_comfy()
    if state == 'idle' and not stop_comfy_if_idle():
        raise SwitchError('comfy_not_offline', '未确认 ComfyUI 停止和显存释放；未回召。', 409)
    if comfy_state() != 'offline' or other_comfy_processes_present() is not False:
        raise SwitchError('comfy_not_offline', '未确认 ComfyUI 进程已退出；未回召。', 409)
    slog('切到 Qwen：确认 ComfyUI 进程已退出，开始验证模型驻留并续租')
    handoff.set('recalling')
    details = []
    if not do_recall(keep='2h', on_error=details.append):
        raise SwitchError('ollama_load_failed', details[-1] if details else 'Qwen4 回召失败。')
    slog('切到 Qwen：已确认模型状态且 ComfyUI 离线')


def warmup_prompt(target):
    from h3_run import WF_PATH, get, ui_to_api
    from qwen_img_run import WF_PATH as IMAGE_WORKFLOW
    if target not in MANUAL_MODELS:
        raise ValueError('未知模型目标')
    prompt = json.loads(Path(WF_PATH if target == 'h3' else IMAGE_WORKFLOW).read_text(encoding='utf-8'))
    info = get(COMFY_URL + '/object_info', timeout=30)
    if target == 'h3':
        prompt = ui_to_api(prompt, info)
        prompt['5']['inputs'].update(prompt='A still view of a quiet lake.', width=256, height=256, length=5)
        prompt['8']['inputs']['steps'] = 1
        for node in prompt.values():
            for key, value in node['inputs'].items():
                if isinstance(value, list) and value[0] == '16':
                    node['inputs'][key] = ['1' if value[1] == 0 else '2', 0]
        del prompt['16']
        prompt['15']['inputs']['filename_prefix'] = 'DSH_H3_Warmup/preview'
    else:
        for node_id in ('12', '4'):
            prompt[node_id]['inputs'].update(width=128, height=128)
        prompt['5']['inputs'].update(steps=1, cfg=1.0)
        for node_id, text in (('6', 'A quiet lake.'), ('7', '')):
            inputs = prompt[node_id]['inputs']
            inputs.pop('prompt', None)
            inputs['text'] = text
        image = ['8', 0]
        del prompt['9']
    if target != 'h3':
        preview = 'PreviewImage'
        if preview not in info:
            raise SwitchError('warmup_failed', 'ComfyUI 没有可验证图像解码的预览输出节点。')
        prompt['9000'] = {'class_type': preview, 'inputs': {'images': image}}
    return prompt


def switch_to_comfyui(handoff, target):
    """Start ComfyUI exclusively and execute a model-specific warmup workflow."""
    global _manual_session
    _manual_session = None
    state = require_safe_comfy()
    if state == 'idle':
        if not stop_comfy_if_idle():
            raise SwitchError('comfy_stop_failed', '未确认旧 ComfyUI 进程和显存已释放；未启动新实例。', 409)
        # Do not treat a managed ComfyUI listener as a foreign process; start_comfy_exclusive will reject any leftover worker.
        if comfy_state() != 'offline' or other_comfy_processes_present() is not False:
            raise SwitchError('comfy_stop_failed', '未确认所有受管 ComfyUI worker 已退出；未启动新实例。', 409)
    if comfy_state() != 'offline' or other_comfy_processes_present() is not False:
        raise SwitchError('comfy_not_offline', '未确认 ComfyUI 已停止；未启动新实例。', 409)
    slog('切到 ComfyUI：释放并停止 Ollama 服务')
    handoff.allow_recovery()
    details = []
    if not do_release(on_error=details.append):
        detail = details[-1] if details else '未确认 Ollama 服务和进程已退出。'
        raise SwitchError('ollama_release_failed', f'{detail} 未启动 ComfyUI。')
    handoff.set('starting')
    if not start_comfy_exclusive(issue_ticket=False):
        raise SwitchError('comfy_start_failed', '未确认 ComfyUI 独占就绪；请检查服务及显存状态。')
    workers = managed_workers()
    if not workers:
        raise SwitchError('comfy_identity_unknown', '无法确认待预热的 ComfyUI 实例。')
    label = MANUAL_MODELS[target]
    slog(f'ComfyUI 已就绪，开始预热 {label}')
    handoff.set('preparing')
    try:
        result = _submit(warmup_prompt(target), fresh_ticket=True, minimum_free_mib=0)
        _wait_prompt(result['prompt_id'], timeout=900)
        if managed_workers() != workers:
            raise SwitchError('comfy_identity_unknown', '预热期间受管 ComfyUI 实例发生变化。')
        _manual_session = (target, workers)
        slog(f'{label} 预热完成，可在 ComfyUI 中手动排队')
    except ComfyAdmissionError as exc:
        raise SwitchError('warmup_validation', str(exc), 400) from exc
    except SchedulerError as exc:
        raise SwitchError('warmup_failed', str(exc)) from exc


# ---------- 页面 ----------

PAGE = r"""<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<title>GPU 切换控制台 · 本地视频工作流</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root { color-scheme: dark; }
  body { font-family: "Segoe UI", system-ui, sans-serif; background: #14161a; color: #e6e6e6;
         margin: 0; padding: 24px; display: flex; justify-content: center; }
  .card { width: 640px; max-width: 100%; background: #1e2128; border: 1px solid #2c313a;
          border-radius: 14px; padding: 22px 26px; }
  h1 { font-size: 18px; margin: 0 0 4px; }
  .sub { color: #8b93a1; font-size: 12.5px; margin-bottom: 18px; }
  .row { display: flex; justify-content: space-between; padding: 7px 0;
         border-bottom: 1px solid #262b33; font-size: 14px; }
  .row:last-of-type { border-bottom: none; }
  .k { color: #8b93a1; }
  .v { font-variant-numeric: tabular-nums; }
  #handoff { max-width: 72%; overflow-wrap: anywhere; text-align: right; }
  .ok { color: #4ade80; } .bad { color: #f87171; } .warn { color: #fbbf24; }
  .bar { height: 10px; background: #262b33; border-radius: 5px; overflow: hidden; margin: 6px 0 2px; }
  .bar > div { height: 100%; background: linear-gradient(90deg, #34d399, #fbbf24, #f87171);
               border-radius: 5px; transition: width .5s; }
  .btns { display: flex; gap: 10px; margin-top: 20px; }
  button { flex: 1; padding: 13px 10px; font-size: 14.5px; border-radius: 10px; cursor: pointer;
           border: 1px solid #3a4150; background: #262b33; color: #e6e6e6; transition: .15s; }
  button:hover:not(:disabled) { background: #2f3542; border-color: #4a5568; }
  button:disabled { opacity: .45; cursor: not-allowed; }
  button.primary { background: #2b3a55; border-color: #3d5a8a; }
  button.primary:hover:not(:disabled) { background: #33466a; }
  .mode { font-size: 15px; font-weight: 600; }
  .stale { color: #fbbf24; font-size: 12px; }
  .log { margin-top: 18px; border-top: 1px solid #262b33; padding-top: 10px; }
  .log h2 { font-size: 12px; color: #8b93a1; margin: 0 0 6px; font-weight: 600; }
  .log pre { font-size: 11.5px; color: #9aa3b2; margin: 0; max-height: 140px; overflow-y: auto;
             white-space: pre-wrap; font-family: Consolas, monospace; }
  .log pre .err { color: #f87171; }
  #msg { margin-top: 12px; font-size: 13px; min-height: 18px; color: #8b93a1; }
</style></head><body>
<div class="card">
  <h1>GPU 切换控制台</h1>
  <div class="sub">手动切换 · 守卫仅告警，不会自动切换 <span id="stale"></span><br>
    切换会真实预热 MiniMax H3 或 Qwen-Image 2.1；成功后可在 <a href="http://127.0.0.1:8188/" target="_blank" rel="noopener">ComfyUI</a> 手动 Queue。每次提交持有 GPU 锁直至终态。</div>

  <div class="row"><span class="k">观测状态</span><span class="v mode" id="mode">…</span></div>
  <div class="row"><span class="k">GPU 协调锁</span><span class="v" id="gpu-lock">…</span></div>
  <div class="row"><span class="k">共享切换事务</span><span class="v" id="handoff">…</span></div>
  <div class="row"><span class="k">Ollama 服务</span><span class="v" id="ollama">…</span></div>
  <div class="row"><span class="k">配置的 Ollama 模型</span><span class="v" id="qwen">…</span></div>
  <div class="row"><span class="k">ComfyUI</span><span class="v" id="comfy">…</span></div>
  <div class="row"><span class="k">ComfyUI 最近使用的模型</span><span class="v" id="cmodel">…</span></div>
  <div class="row"><span class="k">生成队列</span><span class="v" id="queue">…</span></div>
  <div class="row"><span class="k">显存占用</span><span class="v" id="gpu">…</span></div>
  <div class="bar"><div id="gpubar" style="width:0%"></div></div>

  <div class="btns">
    <button id="btn-qwen" class="primary" disabled>切到 Qwen4</button>
    <button id="btn-comfy" disabled>切到 MiniMax H3</button>
    <button id="btn-img" disabled>切到 Qwen-Image 2.1</button>
  </div>
  <div id="msg" role="status"></div>
  <div id="guard" class="warn" role="status"></div>

  <div class="log"><h2>切换日志</h2><pre id="log">…</pre></div>
</div>
<script>
const $ = id => document.getElementById(id);
let requestPending = false;
let switchBlocked = true;
let statusRequest = 0;

function showState(id, value, yes, no) {
  const el = $(id);
  el.textContent = value === true ? yes : value === false ? no : '未知';
  el.className = 'v ' + (value === true ? 'ok' : value === false ? 'bad' : 'warn');
}
const MODES = {
  qwen: 'Ollama · 已加载配置模型', comfyui: 'ComfyUI 可达',
  overlap: 'Ollama 有驻留模型，ComfyUI 可达', ollama: 'Ollama · 有驻留模型',
  ollama_idle: 'Ollama 空闲 (无驻留模型)', idle: '两项服务均离线', unknown: '无法确认'
};

function shortModel(n) {
  return typeof n === 'string' ? n.replace(/\.safetensors$/i, '') : null;
}

function comfyModelText(s) {
  const cl = s.comfy_loaded || {};
  if (s.comfyui === false) return '不可用 (ComfyUI 离线)';
  if (!cl.model) return '未知 / 无可用历史';
  const label = ({h3: 'MiniMax H3', qwenimage: 'Qwen-Image 2.1'})[cl.model] || '其他';
  const parts = [shortModel(cl.unet)];
  if (shortModel(cl.lora)) parts.push('LoRA: ' + shortModel(cl.lora));
  if (cl.last_run) parts.push('上次 ' + cl.last_run);
  if (cl.status === 'error') parts.push('上次失败');
  const detail = parts.filter(Boolean).join(' · ');
  return detail ? label + ' (' + detail + ')' : label;
}

const HANDOFF_PHASES = {
  releasing: '释放显存', starting: '启动服务', preparing: '准备工作流', generating: '生成中',
  terminal: '任务已结束', between_stages: '阶段间切换', recalling: '回召 Qwen4'
};
const HANDOFF_TARGETS = {qwen: 'Qwen4', comfyui: 'ComfyUI 服务', h3: 'MiniMax H3', qwenimage: 'Qwen-Image 2.1'};
const HANDOFF_OUTCOMES = {
  qwen4_restored: '已恢复 Qwen4', unsafe_state_for_recovery: '当前条件不允许安全恢复',
  recall_failed: 'Qwen4 恢复失败', recovery_not_permitted: '本次事务未执行自动恢复',
  submission_unknown: '提交结果待核对', recovery_error: '恢复检查失败',
  history_success: '已核对：ComfyUI 任务成功', history_error: '已核对：ComfyUI 任务失败',
  comfy_stopped_outcome_unknown: '已核对：ComfyUI 已退出，旧任务结果未知'
};
const LOCK_LABELS = {busy: '占用中', free: '空闲', unknown: '未知'};

function showHandoff(s) {
  const lock = $('gpu-lock');
  lock.textContent = LOCK_LABELS[s.gpu_lock] || LOCK_LABELS.unknown;
  lock.className = 'v ' + (s.gpu_lock === 'free' ? 'ok' : 'warn');

  const t = s.handoff || {};
  const state = s.handoff_state;
  const label = {
    idle: '空闲', active: '进行中', failed: t.phase === 'failed' ? '失败' : '中断（GPU 锁已释放）',
    unknown: '无法确认'
  }[state] || '无法确认';
  const details = [label];
  if (t.phase === 'finished' && state === 'idle') details.push('上次已完成');
  if (t.stale === true) details.push('记录未近期更新（活动状态以 GPU 锁为准）');
  if (Object.hasOwn(HANDOFF_PHASES, t.phase)) details.push(HANDOFF_PHASES[t.phase]);
  if (t.target) details.push(Object.hasOwn(HANDOFF_TARGETS, t.target) ? HANDOFF_TARGETS[t.target] : t.target);
  if (t.source) details.push(t.source === 'console' ? '手动切换' : t.source);
  if (t.failure) details.push(t.failure);
  if (t.outcome && t.outcome !== 'complete') {
    details.push(Object.hasOwn(HANDOFF_OUTCOMES, t.outcome) ? HANDOFF_OUTCOMES[t.outcome] : t.outcome);
  }
  const updated = Date.parse(t.updated_at);
  if (Number.isFinite(updated)) details.push(new Date(updated).toLocaleString());
  $('handoff').textContent = details.filter(Boolean).join(' · ');
  $('handoff').className = 'v ' + (state === 'failed' ? 'bad' : state === 'idle' ? 'ok' : 'warn');

}

const SWITCH_BLOCK_LABELS = {
  switching: '切换正在进行。', gpu_busy: 'GPU 锁被占用。', gpu_lock_unknown: '无法确认 GPU 锁状态。',
  handoff_unknown: '无法读取 GPU 事务记录。', submission_unknown: '提交结果未确认。',
  status_stale: '状态探测未刷新，暂不能切换。', comfy_busy: 'ComfyUI 有运行或排队任务。',
  comfy_unknown: '无法确认 ComfyUI 队列状态。', ollama_models_unknown: '无法确认 Ollama 模型驻留。'
};

function updateButtons() {
  for (const id of ['btn-qwen', 'btn-comfy', 'btn-img']) $(id).disabled = requestPending || switchBlocked;
}

async function refresh() {
  const id = ++statusRequest;
  try {
    const r = await fetch('/api/status', {cache: 'no-store'});
    if (!r.ok) throw new Error('Status HTTP ' + r.status);
    const s = await r.json();
    if (id !== statusRequest) return;
    $('mode').textContent = MODES[s.mode] || MODES.unknown;
    showHandoff(s);
    showState('ollama', s.ollama, 'API 可达', '离线');
    showState('qwen', s.qwen_loaded, '已加载', '未加载');
    showState('comfy', s.comfyui, '队列 API 可达', '离线');
    $('cmodel').textContent = comfyModelText(s);
    $('queue').textContent = !s.queue ? (s.comfy_state === 'offline' ? '不可用 (离线)' : '未知')
      : s.comfy_state === 'busy' ? ('运行 ' + s.queue.running + ' · 排队 ' + s.queue.pending) : '空闲';
    $('gpu').textContent = s.gpu_used != null
      ? (s.gpu_used + ' / ' + s.gpu_total + ' MiB · 空闲 ' + s.gpu_free + ' MiB') : '未知';
    $('gpubar').style.width = s.gpu_used != null ? (s.gpu_used / s.gpu_total * 100) + '%' : '0%';
    $('stale').textContent = s.stale ? '· 等待最新探测' : s.switching ? '· 正在手动切换' : '';
    const reason = s.switch_block_reason;
    const blockLabel = reason === 'submission_unknown' ? (s.switch_recovery_hint || SWITCH_BLOCK_LABELS.submission_unknown)
      : Object.hasOwn(SWITCH_BLOCK_LABELS, reason) ? SWITCH_BLOCK_LABELS[reason] : '';
    const warning = s.guard && s.guard.code !== reason ? s.guard.message : '';
    $('guard').textContent = [blockLabel, warning].filter(Boolean).join(' ');
    switchBlocked = reason !== null; // Missing or unrecognized decision also disables switching.
    updateButtons();
  } catch (e) {
    if (id !== statusRequest) return;
    $('stale').textContent = '· 控制台状态请求失败';
    showHandoff({});
    switchBlocked = true;
    updateButtons();
  }
}

async function refreshLog() {
  try {
    const j = await (await fetch('/api/switch/log')).json();
    const el = $('log');
    const lines = (j.log || []).map(e => {
      const line = document.createElement('span');
      line.className = e.level === 'error' ? 'bad' : e.level === 'warning' ? 'warn' : '';
      const t = new Date(e.ts * 1000).toLocaleTimeString();
      line.textContent = '[' + t + '] ' + e.text + '\n';
      return line;
    });
    el.replaceChildren(...(lines.length ? lines : ['(暂无)']));
    el.scrollTop = el.scrollHeight;
  } catch (e) { /* ignore */ }
}

async function doSwitch(target, label) {
  if (requestPending || switchBlocked) return;
  requestPending = true;
  updateButtons();
  $('msg').textContent = label + ' 中…';
  try {
    const r = await fetch('/api/switch/' + target, {method: 'POST'});
    const j = await r.json();
    $('msg').textContent = j.ok ? '✅ ' + label + ' 完成' : '❌ ' + label + ' 失败: ' + (j.error || r.status);
  } catch (e) {
    $('msg').textContent = '❌ 请求失败，切换结果未知: ' + e.message;
  } finally {
    requestPending = false;
    switchBlocked = true; // Do not re-enable on the pre-switch snapshot.
    ++statusRequest;
    updateButtons();
    refresh();
    refreshLog();
  }
}

$('btn-qwen').onclick  = () => doSwitch('qwen', '切到 Qwen4');
$('btn-comfy').onclick = () => doSwitch('comfyui', '切到 MiniMax H3');
$('btn-img').onclick = () => doSwitch('qwenimage', '切到 Qwen-Image 2.1');

refresh(); refreshLog();
setInterval(refresh, 3000);
setInterval(refreshLog, 5000);
</script></body></html>
"""

# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype='application/json; charset=utf-8'):
        raw = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(raw)))
        if self.path == '/api/manual/prompt' and self.headers.get('Origin') == MANUAL_ORIGIN:
            self.send_header('Access-Control-Allow-Origin', MANUAL_ORIGIN)
            self.send_header('Vary', 'Origin')
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == '/' or self.path.startswith('/?'):
            self._send(200, PAGE, 'text/html; charset=utf-8')
        elif self.path == '/api/status':
            self._send(200, json.dumps(status_json(), ensure_ascii=False))
        elif self.path == '/api/switch/log':
            with _log_lock:
                entries = [{'ts': t, 'level': l, 'text': x} for t, l, x in _switch_log]
            self._send(200, json.dumps({'log': entries}, ensure_ascii=False))
        else:
            self._send(404, '{"error":"not found"}')

    def do_OPTIONS(self):
        if self.path != '/api/manual/prompt' or self.headers.get('Origin') != MANUAL_ORIGIN:
            self._send(403, '{}')
            return
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', MANUAL_ORIGIN)
        self.send_header('Access-Control-Allow-Methods', 'POST')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Vary', 'Origin')
        self.end_headers()

    def manual_prompt(self):
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if self.headers.get('Origin') != MANUAL_ORIGIN:
                self._send(403, '{}')
                return
            if self.headers.get_content_type() != 'application/json' or not 0 < size <= 16 * 1024**2:
                raise ValueError('无效的工作流请求')
            self.connection.settimeout(15)
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError('无效的工作流请求')
            prompt = body.get('prompt')
            if not isinstance(prompt, dict) or not prompt:
                raise ValueError('工作流为空')
            metadata = {key: body[key] for key in ('client_id', 'extra_data', 'partial_execution_targets', 'front', 'number') if key in body}
        except (OSError, ValueError) as exc:
            self._send(400, json.dumps({'error': {'message': str(exc)}, 'node_errors': {}}))
            return
        if not _switch_lock.acquire(blocking=False):
            self._send(409, json.dumps({'error': {'message': 'GPU 正在执行切换或生成'}, 'node_errors': {}}))
            return
        accepted = False
        try:
            with gpu_session():
                session = _manual_session
                if not session or managed_workers() != session[1]:
                    raise GpuBusy('请先在 GPU 控制台切到 H3 或 Qwen-Image 2.1')
                with tracked_handoff(source='console-manual', target=session[0]):
                    # The selected model may already occupy VRAM in this managed worker.
                    result = _submit(prompt, fresh_ticket=True, metadata=metadata, minimum_free_mib=0)
                    accepted = True
                    try:
                        self._send(200, json.dumps(result, ensure_ascii=False))
                    except OSError as exc:
                        slerr(f'手动排队响应断开: {exc}')
                    _wait_prompt(result['prompt_id'], timeout=3600)
        except ComfyAdmissionError as exc:
            self._send(exc.status, json.dumps(exc.payload, ensure_ascii=False))
        except (GpuBusy, SchedulerError, OSError, ValueError) as exc:
            slerr(f'手动排队: {exc}')
            if not accepted:
                self._send(409, json.dumps({'error': {'message': str(exc)}, 'node_errors': {}}, ensure_ascii=False))
        finally:
            invalidate_status()
            _switch_lock.release()

    def do_POST(self):
        if self.path == '/api/manual/prompt':
            self.manual_prompt()
            return
        target = self.path.rsplit('/', 1)[-1]
        if self.path not in ('/api/switch/qwen', '/api/switch/comfyui',
                             '/api/switch/qwenimage'):
            self._send(404, '{"error":"not found"}')
            return

        if target == 'comfyui':
            target = 'h3'

        error = None
        if not _switch_lock.acquire(blocking=False):
            error = SwitchError('gpu_busy', '已有 GPU 切换正在进行；请稍后再试。', 409)
        else:
            entered = False
            try:
                with gpu_session():
                    entered = True
                    with tracked_handoff(source='console', target=target) as handoff:
                        if target == 'qwen':
                            switch_to_qwen(handoff)
                        else:
                            switch_to_comfyui(handoff, target)
            except GpuBusy as exc:
                if not entered:
                    error = SwitchError('gpu_busy', 'GPU 正由其他协作任务使用；请稍后再试。', 409)
                else:
                    record = read_status()
                    detail = str(exc) or 'GPU 安全条件未满足。'
                    if record.get('phase') == 'unknown':
                        error = SwitchError('handoff_unknown', detail, 503)
                    elif submission_unresolved(record):
                        error = SwitchError('submission_unknown', reconciliation_hint(record), 409)
                    else:
                        error = SwitchError('gpu_guard_refused', detail, 409)
            except SwitchError as e:
                error = e
            except OSError as e:
                if not entered:
                    error = SwitchError('gpu_lock_error', '无法取得 GPU 协调锁；未切换。', 503)
                else:
                    error = SwitchError('switch_io_error', '切换或释放 GPU 锁时发生 I/O 错误；请检查当前状态。', 500)
                slerr(f'{target}: {type(e).__name__}: {e}')
            except Exception as e:
                error = SwitchError('switch_error', '切换时发生意外错误；请检查当前状态及日志。', 500)
                slerr(f'{target}: {type(e).__name__}: {e}')
            finally:
                if entered:
                    invalidate_status()
                _switch_lock.release()

        result = {'ok': error is None, 'status': status_json()}
        if error is not None:
            result.update(code=error.code, error=str(error))
            if error.code != 'gpu_busy':
                slerr(f'{target}: {error}')
        self._send(error.http_status if error else 200, json.dumps(result, ensure_ascii=False))


    def log_message(self, *a):
        pass

class Server(ThreadingHTTPServer):
    # Windows 下默认 SO_REUSEADDR 会导致同端口被重复绑定 (实测出双实例), 必须关掉
    allow_reuse_address = False

if __name__ == '__main__':
    # A scheduled-task restart can briefly overlap with the previous listener.
    # Keep exclusive binding, but retry that transient error before exiting.
    for attempt in range(15):
        try:
            srv = Server(('127.0.0.1', PORT), Handler)
            break
        except OSError as exc:
            if getattr(exc, 'winerror', None) != 10048 or attempt == 14:
                raise
            time.sleep(2)
    threading.Thread(target=_poll_loop, daemon=True).start()
    srv.serve_forever()