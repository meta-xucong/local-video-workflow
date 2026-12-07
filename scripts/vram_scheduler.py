# -*- coding: utf-8 -*-
r"""
VRAM 显存调度器 — MiniMax H3 技能 2.0 核心组件
================================================
RTX 5090 32GB 显存互斥场景下, 在 Ollama (qwen4-uncensored) 和
ComfyUI (H3 / Qwen-Image 2.1) 之间自动让位与回召。

子命令:
  release   卸载 Ollama 模型, 让出显存给 ComfyUI
  submit    提交工作流到 ComfyUI, 返回 prompt_id
  wait      轮询 ComfyUI 队列直到空闲
  recall    重新加载 qwen4-uncensored 到显存
  run       release + submit + wait + recall 一步到位
  status    当前状态快照

环境变量 (均有默认值):
  OLLAMA_URL          http://127.0.0.1:11434
  OLLAMA_MODEL        qwen4-uncensored:latest
  VRAM_RECALL_KEEP    30m          (recall 后的 keep_alive)
  VRAM_WAIT_TIMEOUT   3600         (wait 超时秒数)
  VRAM_POLL_INTERVAL  3            (轮询间隔秒数)
  COMFYUI_URL         http://127.0.0.1:8188

退出码:
  0  成功 / 1  参数或提交错误 / 2  服务不可达 / 3  超时 / 4  未知
"""
import io
import json
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error

# ── stdout 编码修复 (CP936 终端下 emoji/中文) ────────
if hasattr(sys.stdout, 'buffer'):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8',
                                  errors='replace')
if hasattr(sys.stderr, 'buffer'):
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8',
                                  errors='replace')

# ── 常量 ──────────────────────────────────────────────
OLLAMA_URL = os.environ.get('OLLAMA_URL', 'http://127.0.0.1:11434')
OLLAMA_MODEL = os.environ.get('OLLAMA_MODEL', 'qwen4-uncensored:latest')
COMFYUI_URL = os.environ.get('COMFYUI_URL', 'http://127.0.0.1:8188')
RECALL_KEEP = os.environ.get('VRAM_RECALL_KEEP', '30m')
WAIT_TIMEOUT = int(os.environ.get('VRAM_WAIT_TIMEOUT', '3600'))
POLL_INTERVAL = int(os.environ.get('VRAM_POLL_INTERVAL', '3'))

NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW


def _find_ollama_exe():
    """定位 ollama.exe (计划任务/PATH/硬编码路径)"""
    candidates = [
        r'C:\Users\Administrator\AppData\Local\Programs\Ollama\ollama.exe',
        r'C:\Program Files\Ollama\ollama.exe',
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return 'ollama'


OLLAMA_EXE = _find_ollama_exe()


# ── HTTP 工具 ─────────────────────────────────────────
def _http_json(url, payload=None, timeout=10):
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def _http_post(url, payload, timeout=30):
    data = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(url, data=data,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


# ── 状态查询 ──────────────────────────────────────────
def ollama_alive():
    try:
        _http_json(OLLAMA_URL + '/api/version', timeout=3)
        return True
    except Exception:
        return False


def comfyui_alive():
    try:
        _http_json(COMFYUI_URL + '/system_stats', timeout=3)
        return True
    except Exception:
        return False


def ollama_loaded_models():
    """返回已加载到显存的模型名列表"""
    try:
        ps = _http_json(OLLAMA_URL + '/api/ps', timeout=3)
        return [m.get('model', '') for m in ps.get('models', [])]
    except Exception:
        return []


def comfyui_idle():
    """ComfyUI 队列空闲 = queue_running 和 queue_pending 均为空"""
    try:
        q = _http_json(COMFYUI_URL + '/queue', timeout=5)
        running = q.get('queue_running', [])
        pending = q.get('queue_pending', [])
        return len(running) == 0 and len(pending) == 0
    except Exception:
        return False


def gpu_used_mib():
    try:
        out = subprocess.run(
            ['nvidia-smi', '--query-gpu=memory.used', '--format=csv,noheader,nounits'],
            capture_output=True, timeout=10, creationflags=NO_WINDOW).stdout
        return int(out.decode().strip().splitlines()[0])
    except Exception:
        return None


# ── release: 卸载 Ollama 模型 ─────────────────────────
def do_release():
    """卸载 Ollama 模型, 让出显存。
    策略: 先尝试 `ollama stop <model>`; 若 Ollama 不在运行则跳过。
    """
    if not ollama_alive():
        print('[release] Ollama 未运行, 跳过 (无显存占用)')
        return True

    loaded = ollama_loaded_models()
    target = OLLAMA_MODEL.split(':')[0]  # 去掉 :latest 后缀
    matched = [m for m in loaded if target in m]

    if not matched:
        print(f'[release] Ollama 运行中但 {OLLAMA_MODEL} 未加载 (已加载: {loaded or "无"}), 跳过')
        return True

    print(f'[release] 卸载 {OLLAMA_MODEL} ...')
    try:
        subprocess.run(
            [OLLAMA_EXE, 'stop', OLLAMA_MODEL],
            capture_output=True, timeout=30, creationflags=NO_WINDOW)
    except Exception as e:
        print(f'[release] ollama stop 命令异常: {e}')

    # 轮询确认卸载
    deadline = time.time() + 30
    while time.time() < deadline:
        loaded = ollama_loaded_models()
        if not any(target in m for m in loaded):
            print(f'[release] ✅ {OLLAMA_MODEL} 已卸载')
            return True
        time.sleep(1)

    print(f'[release] ⚠️  30s 内未确认卸载, 当前已加载: {ollama_loaded_models()}')
    return True  # 继续, 不阻塞


# ── submit: 提交工作流 ─────────────────────────────────
def do_submit(workflow_path):
    """提交 API 格式工作流到 ComfyUI /prompt, 返回 prompt_id"""
    if not comfyui_alive():
        print('[submit] ❌ ComfyUI 未运行')
        sys.exit(2)

    with open(workflow_path, 'r', encoding='utf-8') as f:
        prompt = json.load(f)

    # 确保是 API 格式 (有 class_type)
    if isinstance(prompt, dict) and 'nodes' in prompt and 'links' in prompt:
        # UI 格式 — 需要转换, 但 scheduler 不内置转换, 委托 h3_run.py
        print('[submit] 检测到 UI 格式工作流, 建议先通过 h3_run.py 转换')
        print('[submit] 或使用 --prompt-id 直接传入已转换的 prompt_id')
        sys.exit(1)

    try:
        resp = _http_post(COMFYUI_URL + '/prompt', {'prompt': prompt}, timeout=30)
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', errors='replace')
        print(f'[submit] ❌ HTTP {e.code}: {body[:500]}')
        sys.exit(1)
    except Exception as e:
        print(f'[submit] ❌ {e}')
        sys.exit(1)

    prompt_id = resp.get('prompt_id', '')
    if not prompt_id:
        print(f'[submit] ❌ 响应无 prompt_id: {resp}')
        sys.exit(1)

    print(f'[submit] ✅ prompt_id = {prompt_id}')
    return prompt_id


# ── wait: 等待队列空闲 ─────────────────────────────────
def do_wait(timeout=None):
    """轮询 ComfyUI 队列直到空闲, 返回 True/False"""
    if timeout is None:
        timeout = WAIT_TIMEOUT

    if not comfyui_alive():
        print('[wait] ❌ ComfyUI 未运行')
        return False

    print(f'[wait] 等待队列空闲 (超时 {timeout}s, 间隔 {POLL_INTERVAL}s) ...')
    deadline = time.time() + timeout
    last_log = 0

    while time.time() < deadline:
        if comfyui_idle():
            print(f'[wait] ✅ 队列空闲')
            return True
        # 每 60s 打一次心跳
        now = time.time()
        if now - last_log > 60:
            elapsed = int(now - (deadline - timeout))
            print(f'[wait] ... {elapsed}s 已过')
            last_log = now
        time.sleep(POLL_INTERVAL)

    print(f'[wait] ⚠️  超时 ({timeout}s), 队列可能仍忙')
    return False


# ── recall: 回召 qwen4-uncensored ─────────────────────
def do_recall(keep=None):
    """重新加载模型到显存。
    策略: 用 `ollama run <model>` 发一个空请求触发加载,
    然后轮询 /api/ps 确认加载完成。
    """
    if keep is None:
        keep = RECALL_KEEP

    if not ollama_alive():
        print('[recall] Ollama 服务未运行, 尝试启动 ...')
        # 尝试通过 ollama serve 启动 (后台)
        try:
            subprocess.Popen(
                [OLLAMA_EXE, 'serve'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=NO_WINDOW | 0x00000200)  # DETACHED_PROCESS
            print('[recall] ollama serve 已启动, 等待 5s ...')
            time.sleep(5)
        except Exception:
            pass

        if not ollama_alive():
            print('[recall] ❌ Ollama 仍不可达, 请手动启动')
            return False

    # 检查是否已加载
    loaded = ollama_loaded_models()
    target = OLLAMA_MODEL.split(':')[0]
    if any(target in m for m in loaded):
        print(f'[recall] ✅ {OLLAMA_MODEL} 已在显存中')
        return True

    print(f'[recall] 加载 {OLLAMA_MODEL} (keep_alive={keep}) ...')
    # 用 /api/generate 触发加载 (stream=false, 空 prompt)
    try:
        _http_post(OLLAMA_URL + '/api/generate', {
            'model': OLLAMA_MODEL,
            'prompt': '',
            'keep_alive': keep,
            'stream': False,
        }, timeout=120)
    except Exception as e:
        print(f'[recall] /api/generate 异常: {e}, 回退到 CLI ...')
        try:
            subprocess.Popen(
                [OLLAMA_EXE, 'run', OLLAMA_MODEL, '--keep-alive', keep, ''],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=NO_WINDOW | 0x00000200)
        except Exception:
            pass

    # 轮询确认加载
    deadline = time.time() + 120
    while time.time() < deadline:
        loaded = ollama_loaded_models()
        if any(target in m for m in loaded):
            print(f'[recall] ✅ {OLLAMA_MODEL} 已加载到显存')
            return True
        time.sleep(2)

    print(f'[recall] ⚠️  120s 内未确认加载, 当前: {ollama_loaded_models()}')
    return True  # 继续, 不阻塞


# ── status: 状态快照 ──────────────────────────────────
def do_status():
    """打印当前完整状态"""
    gpu = gpu_used_mib()
    ollama_up = ollama_alive()
    comfy_up = comfyui_alive()
    loaded = ollama_loaded_models() if ollama_up else []
    idle = comfyui_idle() if comfy_up else None

    target = OLLAMA_MODEL.split(':')[0]
    qwen_loaded = any(target in m for m in loaded)

    lines = [
        '┌─ VRAM Scheduler 状态 ─────────────────────',
        f'│ GPU 显存: {gpu} MiB / 32607 MiB' if gpu else '│ GPU 显存: 未知',
        f'│ Ollama:  {"运行中" if ollama_up else "未运行"}',
        f'│ Qwen4:   {"已加载" if qwen_loaded else "未加载"}',
        f'│ ComfyUI: {"运行中" if comfy_up else "未运行"}',
    ]
    if idle is not None:
        lines.append(f'│ 队列:    {"空闲" if idle else "忙碌"}')
    lines.append(f'│ 已加载模型: {loaded or "无"}')
    lines.append('└──────────────────────────────────')

    for line in lines:
        print(line)


# ── run: 一步到位 ─────────────────────────────────────
def do_run(workflow_path, timeout=None):
    """release + submit + wait + recall"""
    print('=' * 50)
    print('  VRAM Scheduler: run (release → submit → wait → recall)')
    print('=' * 50)

    ok = do_release()
    print()

    prompt_id = do_submit(workflow_path)
    print()

    ok = do_wait(timeout)
    if not ok:
        print('[run] ⚠️  wait 超时, 继续 recall ...')
    print()

    ok = do_recall()
    print()

    print('=' * 50)
    print(f'  完成! prompt_id = {prompt_id}')
    print('=' * 50)


# ── CLI 入口 ──────────────────────────────────────────
def main():
    import argparse
    parser = argparse.ArgumentParser(
        description='VRAM 显存调度器 — Ollama ↔ ComfyUI 自动让位/回召')
    sub = parser.add_subparsers(dest='cmd')

    # status
    sub.add_parser('status', help='当前状态快照')

    # release
    sub.add_parser('release', help='卸载 Ollama 模型, 让出显存')

    # recall
    p_recall = sub.add_parser('recall', help='重新加载模型到显存')
    p_recall.add_argument('--keep', default=None,
                          help=f'keep_alive 时长 (默认 {RECALL_KEEP})')

    # submit
    p_submit = sub.add_parser('submit', help='提交工作流到 ComfyUI')
    p_submit.add_argument('--workflow', required=True,
                          help='API 格式工作流 JSON 路径')

    # wait
    p_wait = sub.add_parser('wait', help='等待 ComfyUI 队列空闲')
    p_wait.add_argument('--timeout', type=int, default=None,
                        help=f'超时秒数 (默认 {WAIT_TIMEOUT})')

    # run
    p_run = sub.add_parser('run', help='release + submit + wait + recall')
    p_run.add_argument('--workflow', required=True,
                       help='API 格式工作流 JSON 路径')
    p_run.add_argument('--timeout', type=int, default=None,
                       help=f'wait 超时秒数 (默认 {WAIT_TIMEOUT})')

    args = parser.parse_args()

    if not args.cmd:
        parser.print_help()
        sys.exit(0)

    if args.cmd == 'status':
        do_status()
    elif args.cmd == 'release':
        ok = do_release()
        sys.exit(0 if ok else 1)
    elif args.cmd == 'recall':
        ok = do_recall(args.keep)
        sys.exit(0 if ok else 1)
    elif args.cmd == 'submit':
        do_submit(args.workflow)
    elif args.cmd == 'wait':
        ok = do_wait(args.timeout)
        sys.exit(0 if ok else 3)
    elif args.cmd == 'run':
        do_run(args.workflow, args.timeout)


if __name__ == '__main__':
    main()