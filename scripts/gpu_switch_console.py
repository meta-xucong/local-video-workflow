# -*- coding: utf-8 -*-
"""
GPU 模式切换控制台 v2 (localhost:8199) — 脱离会话托管, 专为"切换会杀死会话自身模型"问题设计

RTX 5090 32GB 显存互斥, 三种切换目标:
  Qwen 模式          = 停 ComfyUI -> 起 Ollama -> 预热加载 qwen4-uncensored (keep_alive 2h)
  ComfyUI (H3) 模式  = 停 Ollama -> 计划任务拉起 ComfyUI_H3 -> 等 8188 就绪 (视频生成)
  Qwen-Image 2.1 模式 = 停 Ollama -> 计划任务拉起 ComfyUI_H3 -> 等 8188 就绪 (图片生成)
  后两者物理上是同一条路径 (H3 与 Qwen-Image 2.1 共用同一 ComfyUI 实例), 仅语义/标签不同。

与 vram_scheduler.py 的关系: 调度器负责自动释放/回收 (DSH 会话内), 本控制台是
手动恢复备选 + 状态可视化。技能执行第一步就把本页面开在 DSH 右侧浏览器里。

路由:
  GET  /                    控制台页面
  GET  /api/status          JSON: 模式/服务健康/显存/队列
  GET  /api/switch/log      JSON: 切换日志 (最近 20 条)
  POST /api/switch/qwen     切到 Qwen 模式 (同步, 约 40-60s)
  POST /api/switch/comfyui  切到 ComfyUI 模式 (同步, 约 30-60s)
  POST /api/switch/qwenimage 切到 Qwen-Image 2.1 模式 (同上)
"""
import json, os, time, subprocess, threading, urllib.request, collections
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8199
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: 防止每次 nvidia-smi/netstat 调用弹出终端窗口
OLLAMA = r'C:\Users\Administrator\AppData\Local\Programs\Ollama\ollama.exe'
OLLAMA_BASE = 'http://127.0.0.1:11434'
COMFY_BASE = 'http://127.0.0.1:8188'
TASK_NAME = 'ComfyUI_H3'
MODEL = 'qwen4-uncensored'
COMFY_PORT = 8188

_switch_lock = threading.Lock()
_status_lock = threading.Lock()
_switch_log = collections.deque(maxlen=20)  # [(ts, level, text), ...]


def slog(text):
    _switch_log.append((time.time(), 'info', text))

def slerr(text):
    _switch_log.append((time.time(), 'error', text))

def http_json(url, payload=None, timeout=5):
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))

def gpu_used_mib():
    try:
        out = subprocess.run(['nvidia-smi', '--query-gpu=memory.used',
                              '--format=csv,noheader,nounits'],
                             capture_output=True, timeout=10,
                             creationflags=NO_WINDOW).stdout
        return int(out.decode().strip().splitlines()[0])
    except Exception:
        return None

def pid_on_port(port):
    try:
        raw = subprocess.run(['netstat', '-ano', '-p', 'TCP'],
                             capture_output=True, timeout=15,
                             creationflags=NO_WINDOW).stdout
        out = raw.decode('utf-8', errors='replace')
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[3] == 'LISTENING' \
               and parts[1].endswith(f':{port}'):
                return int(parts[4])
    except Exception:
        pass
    return None

def _http_ok(url, timeout=3):
    try:
        http_json(url, timeout=timeout)
        return True
    except Exception:
        return False

# ── ComfyUI 显存模型推断 (从 /history 最新一条工作流解析) ──────────────
# ComfyUI 没有 "当前加载了什么模型" 的 API, 但 /history 里每个 prompt 的
# 节点参数全在: UNETLoader.unet_name / CLIPLoader.clip_name /
# VAELoader.vae_name / LoraLoaderModelOnly.lora_name。取最新一条即可推断
# 显存里躺着谁。手动在 ComfyUI 界面换模型没跑过则推断滞后 (兜底: 手动标记)。

_H3_UNETS = ('minimax_h3_fl2va', 'minimax_h3_ref2va')
_QWENIMG_UNETS = ('qwen_image',)

def _classify_model(unet_name):
    """把 UNet 文件名归类成 h3 / qwenimage / 其他"""
    n = (unet_name or '').lower()
    if any(k in n for k in _H3_UNETS):
        return 'h3'
    if any(k in n for k in _QWENIMG_UNETS):
        return 'qwenimage'
    return 'other'

def comfy_loaded():
    """探测 ComfyUI 显存里当前是哪个模型 (history 最新一条)"""
    out = {'model': None, 'unet': None, 'clip': None, 'vae': None,
           'lora': None, 'last_run': None, 'status': None}
    try:
        hist = http_json(COMFY_BASE + '/history?max_items=1', timeout=3)
    except Exception:
        return out
    if not hist:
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
    if not entry:
        return out
    try:
        nodes = entry.get('prompt', [None, None, {}])[2] or {}
    except Exception:
        nodes = {}
    for nid, node in nodes.items():
        if not isinstance(node, dict):
            continue
        inputs = node.get('inputs', {}) or {}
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
    st = entry.get('status', {}) or {}
    out['status'] = st.get('status_str')
    try:
        m = _re.search(r'"create_time":\s*(\d+)', json.dumps(entry))
        if m:
            out['last_run'] = time.strftime('%m-%d %H:%M',
                                            time.localtime(int(m.group(1)) / 1000))
    except Exception:
        pass
    return out

def get_status():
    """完整探测 (仅由后台轮询线程与切换流程调用, 不在 HTTP 请求线程里执行)"""
    st = {'ollama': False, 'qwen_loaded': False, 'comfyui': False,
          'comfyui_ready': False, 'gpu_used': gpu_used_mib(), 'gpu_total': 32607,
          'switching': False, 'queue': {'running': 0, 'pending': 0},
          'comfy_loaded': {'model': None, 'unet': None, 'clip': None,
                           'vae': None, 'lora': None, 'last_run': None,
                           'status': None}}
    st['ollama'] = _http_ok(OLLAMA_BASE + '/api/version')
    if st['ollama']:
        try:
            ps = http_json(OLLAMA_BASE + '/api/ps', timeout=3)
            st['qwen_loaded'] = any(MODEL in m.get('model', '') for m in ps.get('models', []))
        except Exception:
            pass
    st['comfyui'] = _http_ok(COMFY_BASE + '/system_stats')
    # 端口兜底: 生成期间 HTTP 可能超时, 但 8188 仍在监听 = 进程活着
    if not st['comfyui'] and pid_on_port(COMFY_PORT):
        st['comfyui'] = True
    if st['comfyui']:
        # HTTP 真就绪 (模型已加载可接任务) 与端口监听分开报告
        st['comfyui_ready'] = _http_ok(COMFY_BASE + '/system_stats', timeout=3)
        # 显存里是哪个模型 (history 推断; 失败时保持 None)
        st['comfy_loaded'] = comfy_loaded()
        try:
            q = http_json(COMFY_BASE + '/queue', timeout=3)
            st['queue'] = {'running': len(q.get('queue_running', [])),
                           'pending': len(q.get('queue_pending', []))}
        except Exception:
            pass
    if st['qwen_loaded']:
        st['mode'] = 'qwen'
    elif st['comfyui']:
        # ComfyUI 活着: 按显存模型细分 h3 / qwenimage
        m = st['comfy_loaded'].get('model')
        st['mode'] = 'comfyui:' + m if m else 'comfyui'
    elif st['ollama']:
        st['mode'] = 'ollama_idle'
    else:
        st['mode'] = 'idle'
    st['gpu_free'] = (st['gpu_total'] - st['gpu_used']) if st['gpu_used'] is not None else None
    return st

# 后台轮询: HTTP 请求只读缓存, 永远不会因探测超时而卡住
_poll = {'st': None, 'ts': 0.0}
POLL_INTERVAL = 3

def _poll_loop():
    while True:
        try:
            st = get_status()
            with _status_lock:
                _poll['st'] = st
                _poll['ts'] = time.time()
            guard_check(st)
        except Exception as e:
            slerr('guard/poll error: ' + str(e)[:200])
        time.sleep(POLL_INTERVAL)

def status_json():
    """缓存优先; 缓存为空时同步探测一次 (冷启动)"""
    with _status_lock:
        st, ts = _poll['st'], _poll['ts']
    if st is None:
        st = get_status()
        with _status_lock:
            _poll['st'] = st
            _poll['ts'] = time.time()
        ts = _poll['ts']
    st = dict(st)
    st['age'] = round(time.time() - ts, 1)
    st['stale'] = st['age'] > 15
    return st

# ---------- 切换动作 ----------

def stop_comfyui():
    """停掉 8188 上的 ComfyUI: 先计划任务 End, 再按端口 PID 兜底"""
    subprocess.run(['schtasks', '/End', '/TN', TASK_NAME],
                   capture_output=True, creationflags=NO_WINDOW)
    for _ in range(10):
        if not pid_on_port(COMFY_PORT):
            return True
        time.sleep(1)
    pid = pid_on_port(COMFY_PORT)
    if pid:
        subprocess.run(['taskkill', '/PID', str(pid), '/F'],
                       capture_output=True, creationflags=NO_WINDOW)
        for _ in range(10):
            if not pid_on_port(COMFY_PORT):
                return True
            time.sleep(1)
    return pid_on_port(COMFY_PORT) is None

def stop_ollama():
    """停掉 Ollama 全家 (app/serve/llama-server)"""
    subprocess.run(['taskkill', '/IM', 'ollama app.exe', '/F'],
                   capture_output=True, creationflags=NO_WINDOW)
    subprocess.run(['taskkill', '/IM', 'ollama.exe', '/F'],
                   capture_output=True, creationflags=NO_WINDOW)
    subprocess.run(['taskkill', '/IM', 'llama-server.exe', '/F'],
                   capture_output=True, creationflags=NO_WINDOW)
    for _ in range(10):
        if not _http_ok(OLLAMA_BASE + '/api/version', timeout=2):
            return True
        time.sleep(1)
    return not _http_ok(OLLAMA_BASE + '/api/version', timeout=2)

DETACHED = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

def spawn_serve_detached():
    """从控制台进程拉起 ollama serve (控制台由 GPU_Console 任务承载, 不被回收)"""
    try:
        subprocess.Popen([OLLAMA, 'serve'], creationflags=DETACHED,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False

def switch_to_qwen():
    slog('switch -> qwen: stop ComfyUI')
    stop_comfyui()
    if not _http_ok(OLLAMA_BASE + '/api/version', timeout=2):
        slog('ollama down, spawning serve')
        spawn_serve_detached()
        for _ in range(30):
            if _http_ok(OLLAMA_BASE + '/api/version', timeout=2):
                break
            time.sleep(1)
    if not _http_ok(OLLAMA_BASE + '/api/version', timeout=2):
        slerr('switch -> qwen: ollama serve did not come up in 30s')
        return False
    slog('warm-loading qwen4 (keep_alive 2h)')
    try:
        http_json(OLLAMA_BASE + '/api/generate',
                  {'model': MODEL, 'keep_alive': '2h', 'stream': False,
                   'prompt': 'ok', 'options': {'num_ctx': 8192}},
                  timeout=300)
    except Exception:
        # 预热失败不致命: 可能已被别的请求加载, 继续验证
        pass
    for _ in range(20):
        try:
            ps = http_json(OLLAMA_BASE + '/api/ps', timeout=3)
            if any(MODEL in m.get('model', '') for m in ps.get('models', [])):
                slog('switch -> qwen: done')
                return True
        except Exception:
            pass
        time.sleep(1)
    slerr('switch -> qwen: qwen4 not in /api/ps after warm')
    return False

def switch_to_comfyui():
    """H3 与 Qwen-Image 2.1 共用的物理切换路径"""
    slog('switch -> comfyui: stop ollama')
    stop_ollama()
    slog('starting scheduled task ' + TASK_NAME)
    subprocess.run(['schtasks', '/Run', '/TN', TASK_NAME],
                   capture_output=True, creationflags=NO_WINDOW)
    for _ in range(180):
        if _http_ok(COMFY_BASE + '/system_stats', timeout=3):
            slog('switch -> comfyui: done (8188 ready)')
            return True
        time.sleep(1)
    slerr('switch -> comfyui: 8188 not ready in 180s')
    return False

# ---------- 互斥守卫 ----------
# 规则: qwen4 与 ComfyUI 不允许同时占用显存。
#   - 只在"从不共存 -> 共存"的那一刻判定后来者, 后来者被停掉, 先到者保留
#   - ComfyUI 有活跃任务 (running/pending > 0): 只报警, 不处理; 任务结束后若冲突仍在, 再处理
#   - 控制台启动时就已共存 (无法判定先后): 只报警, 不处理
#   - 手动切换进行中 (_switch_lock 占用): 跳过, 由切换流程自己负责
_guard = {'prev_q': None, 'prev_c': None, 'pending': None, 'alerted': False}

def _active_comfy_tasks(st):
    q = st.get('queue') or {}
    return (q.get('running', 0) + q.get('pending', 0)) > 0

def _guard_act(which):
    """在独立线程里执行 (停 ComfyUI 可能要 20s, 不能卡轮询线程). 调用方已持有 _switch_lock"""
    try:
        if which == 'comfy':
            slog('guard: ComfyUI 为后来者, 与 qwen4 共存, 停止 ComfyUI, 保留 qwen4')
            ok = stop_comfyui()
        else:
            slog('guard: qwen4 为后来者, 与 ComfyUI 共存, 停止 Ollama, 保留 ComfyUI')
            ok = stop_ollama()
        if ok:
            slog('guard: 互斥处理完成')
        else:
            slerr('guard: 停止失败, 请手动检查显存')
    finally:
        _switch_lock.release()

def guard_check(st):
    q, c = bool(st.get('qwen_loaded')), bool(st.get('comfyui'))
    pq, pc = _guard['prev_q'], _guard['prev_c']
    _guard['prev_q'], _guard['prev_c'] = q, c
    if not (q and c):
        _guard['alerted'] = False
        _guard['pending'] = None
        return
    if _switch_lock.locked():
        return
    newcomer = None
    if pq is not None and pc is not None:
        if pq and not pc:
            newcomer = 'comfy'   # qwen4 先在, ComfyUI 后来
        elif pc and not pq:
            newcomer = 'qwen'    # ComfyUI 先在, qwen4 后来
    if newcomer:
        _guard['pending'] = newcomer
    if not _guard['pending']:
        # 启动即共存 或 无新变化: 只报警一次
        if not _guard['alerted']:
            slerr('guard: qwen4 与 ComfyUI 同时加载 (无法判定先后, 不自动处理), 请手动切换')
            _guard['alerted'] = True
        return
    if _active_comfy_tasks(st):
        if not _guard['alerted']:
            slerr('guard: 检测到 qwen4 与 ComfyUI 同时加载, 但 ComfyUI 有活跃任务, 仅报警不处理')
            _guard['alerted'] = True
        return
    if not _switch_lock.acquire(blocking=False):
        return
    which = _guard['pending']
    _guard['pending'] = None
    _guard['alerted'] = False
    threading.Thread(target=_guard_act, args=(which,), daemon=True).start()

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
  <div class="sub">RTX 5090 32GB · 显存互斥 · 手动恢复备选 <span id="stale"></span></div>

  <div class="row"><span class="k">当前模式</span><span class="v mode" id="mode">…</span></div>
  <div class="row"><span class="k">Ollama 服务</span><span class="v" id="ollama">…</span></div>
  <div class="row"><span class="k">qwen4-uncensored</span><span class="v" id="qwen">…</span></div>
  <div class="row"><span class="k">ComfyUI (8188)</span><span class="v" id="comfy">…</span></div>
  <div class="row"><span class="k">ComfyUI 显存模型</span><span class="v" id="cmodel">…</span></div>
  <div class="row"><span class="k">生成队列</span><span class="v" id="queue">…</span></div>
  <div class="row"><span class="k">显存占用</span><span class="v" id="gpu">…</span></div>
  <div class="bar"><div id="gpubar" style="width:0%"></div></div>

  <div class="btns">
    <button id="btn-qwen" class="primary">切到 Qwen4</button>
    <button id="btn-comfy">切到 ComfyUI (H3)</button>
    <button id="btn-img">切到 Qwen-Image 2.1</button>
  </div>
  <div id="msg"></div>

  <div class="log"><h2>切换日志</h2><pre id="log">…</pre></div>
</div>
<script>
const $ = id => document.getElementById(id);
let busy = false;

function yn(b, yes, no) {
  return b ? '<span class="ok">' + yes + '</span>' : '<span class="bad">' + no + '</span>';
}
const MODES = {
  qwen: 'Qwen4 (设计/对话)', comfyui: 'ComfyUI (H3 / Qwen-Image)',
  'comfyui:h3': 'ComfyUI · MiniMax H3', 'comfyui:qwenimage': 'ComfyUI · Qwen-Image 2.1',
  'comfyui:other': 'ComfyUI · 其他模型',
  ollama_idle: 'Ollama 空闲 (未加载模型)', idle: '空闲 (无服务)'
};

function shortModel(n) {
  if (!n) return null;
  return n.replace(/\.safetensors$/i, '');
}

function comfyModelText(s) {
  const cl = s.comfy_loaded || {};
  if (!s.comfyui) return '<span class="bad">ComfyUI 未运行</span>';
  if (!cl.model) return '<span class="warn">未知 (还没跑过任务)</span>';
  let t;
  if (cl.model === 'h3') t = '<span class="ok">MiniMax H3</span>';
  else if (cl.model === 'qwenimage') t = '<span class="ok">Qwen-Image 2.1</span>';
  else t = '<span class="warn">其他</span>';
  const parts = [shortModel(cl.unet)];
  if (cl.lora) parts.push('LoRA: ' + shortModel(cl.lora));
  if (cl.last_run) parts.push('上次 ' + cl.last_run);
  if (cl.status === 'error') parts.push('<span class="bad">上次失败</span>');
  return t + ' <span style="color:#8b93a1;font-size:12px">(' + parts.filter(Boolean).join(' · ') + ')</span>';
}

async function refresh() {
  try {
    const s = await (await fetch('/api/status')).json();
    $('mode').textContent = MODES[s.mode] || s.mode;
    $('ollama').innerHTML = yn(s.ollama, '运行中', '已停止');
    $('qwen').innerHTML = yn(s.qwen_loaded, '已加载', '未加载');
    let c = yn(s.comfyui, '运行中', '已停止');
    if (s.comfyui && !s.comfyui_ready) c += ' <span class="warn">(仅端口)</span>';
    $('comfy').innerHTML = c;
    $('cmodel').innerHTML = comfyModelText(s);
    $('queue').textContent = (s.queue.running + s.queue.pending) > 0
      ? ('运行 ' + s.queue.running + ' · 排队 ' + s.queue.pending) : '空闲';
    $('gpu').textContent = s.gpu_used != null
      ? (s.gpu_used + ' / ' + s.gpu_total + ' MiB · 空闲 ' + s.gpu_free + ' MiB') : '探测失败';
    $('gpubar').style.width = s.gpu_used != null ? (s.gpu_used / s.gpu_total * 100) + '%' : '0%';
    $('stale').textContent = s.stale ? '· 探测暂时无响应' : '';
    if (s.switching && !busy) setBusy(true, '切换中…');
    if (!s.switching && busy) setBusy(false, '');
  } catch (e) { /* 控制台自身不可达 */ }
}

async function refreshLog() {
  try {
    const j = await (await fetch('/api/switch/log')).json();
    const el = $('log');
    el.innerHTML = (j.log || []).map(e => {
      const t = new Date(e.ts * 1000).toLocaleTimeString();
      return '<span class="' + (e.level === 'error' ? 'err' : '') + '">[' + t + '] ' + e.text + '</span>';
    }).join('\\n') || '(暂无)';
    el.scrollTop = el.scrollHeight;
  } catch (e) { /* ignore */ }
}

function setBusy(b, msg) {
  busy = b;
  for (const id of ['btn-qwen', 'btn-comfy', 'btn-img']) $(id).disabled = b;
  $('msg').textContent = msg;
}

async function doSwitch(target, label) {
  if (busy) return;
  setBusy(true, label + ' 中… (最长约 5 分钟, 期间请勿关闭)');
  try {
    const r = await fetch('/api/switch/' + target, { method: 'POST' });
    const j = await r.json();
    if (j.ok) { setBusy(false, '✅ ' + label + ' 完成'); }
    else { setBusy(false, '❌ ' + label + ' 失败: ' + (j.error || r.status)); }
  } catch (e) { setBusy(false, '❌ 请求失败: ' + e.message); }
  refresh(); refreshLog();
}

$('btn-qwen').onclick  = () => doSwitch('qwen', '切到 Qwen4');
$('btn-comfy').onclick = () => doSwitch('comfyui', '切到 ComfyUI (H3)');
$('btn-img').onclick   = () => doSwitch('qwenimage', '切到 Qwen-Image 2.1');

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
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == '/' or self.path.startswith('/?'):
            self._send(200, PAGE, 'text/html; charset=utf-8')
        elif self.path == '/api/status':
            self._send(200, json.dumps(status_json(), ensure_ascii=False))
        elif self.path == '/api/switch/log':
            self._send(200, json.dumps({'log': [{'ts': t, 'level': l, 'text': x}
                                                for t, l, x in _switch_log]},
                                       ensure_ascii=False))
        else:
            self._send(404, '{"error":"not found"}')

    def do_POST(self):
        target = self.path.rsplit('/', 1)[-1]
        if self.path not in ('/api/switch/qwen', '/api/switch/comfyui',
                             '/api/switch/qwenimage'):
            self._send(404, '{"error":"not found"}')
            return
        if _switch_lock.locked():
            self._send(409, '{"ok":false,"error":"switch already in progress"}')
            return
        _switch_lock.acquire()
        ok = False
        try:
            with _status_lock:
                if _poll['st'] is not None:
                    _poll['st']['switching'] = True
            try:
                if target == 'qwen':
                    ok = switch_to_qwen()
                else:
                    # comfyui 与 qwenimage 物理上是同一条路径
                    ok = switch_to_comfyui()
                if not ok:
                    slerr('switch -> ' + target + ': FAILED')
            finally:
                with _status_lock:
                    if _poll['st'] is not None:
                        _poll['st']['switching'] = False
                _switch_lock.release()
            if ok:
                self._send(200, json.dumps({'ok': True, 'status': get_status()},
                                           ensure_ascii=False))
            else:
                self._send(500, json.dumps({'ok': False, 'error': 'switch failed',
                                            'status': get_status()},
                                           ensure_ascii=False))
        except Exception as e:
            if _switch_lock.locked():
                _switch_lock.release()
            self._send(500, json.dumps({'ok': False, 'error': str(e)},
                                       ensure_ascii=False))

    def log_message(self, *a):
        pass

class Server(ThreadingHTTPServer):
    # Windows 下默认 SO_REUSEADDR 会导致同端口被重复绑定 (实测出双实例), 必须关掉
    allow_reuse_address = False

if __name__ == '__main__':
    threading.Thread(target=_poll_loop, daemon=True).start()
    srv = Server(('127.0.0.1', PORT), Handler)
    print(f'GPU switch console v2 on http://127.0.0.1:{PORT}')
    srv.serve_forever()