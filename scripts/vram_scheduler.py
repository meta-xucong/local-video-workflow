# -*- coding: utf-8 -*-
"""显存调度器：在共享 GPU 锁内完成 Ollama ↔ ComfyUI 切换。

``do_release`` 和 ``do_recall`` 供已持有 ``gpu_session`` 的调用方使用。
调用方必须在释放前确认 ComfyUI 安全，并在回召前确认 ComfyUI 已停止。
独立的 release/recall 仅供手动切换；完整生成请使用 run。
"""
import argparse
from decimal import Decimal
from http.client import HTTPException
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from urllib.parse import quote, urlsplit

from gpu_coordination import (
    COMFY_URL, NO_WINDOW, OLLAMA_URL, GpuBusy, comfy_state, confirmed_refusal,
    ensure_comfy_started, gpu_session, require_comfy_safe, stop_comfy_if_idle,
)

OLLAMA_MODEL = os.environ.get('OLLAMA_MODEL', 'qwen4-uncensored:latest')
RECALL_KEEP = os.environ.get('VRAM_RECALL_KEEP', '30m')
WAIT_TIMEOUT = int(os.environ.get('VRAM_WAIT_TIMEOUT', '3600'))
POLL_INTERVAL = max(1, int(os.environ.get('VRAM_POLL_INTERVAL', '3')))
API_TIMEOUT = 4
RELEASE_TIMEOUT = 30
RECALL_TIMEOUT = 120
OLLAMA_START_TIMEOUT = 20


class SchedulerError(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def _remaining(deadline, limit):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SchedulerError('未在期限内确认操作完成', code=3)
    return min(remaining, limit)


def _pause(deadline, interval):
    time.sleep(_remaining(deadline, interval))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_json(url, payload=None, timeout=API_TIMEOUT):
    endpoint = urlsplit(url)
    if (endpoint.scheme not in ('http', 'https') or endpoint.hostname is None
            or endpoint.username is not None or endpoint.query or endpoint.fragment):
        raise ValueError('API 端点必须是直接的 HTTP(S) URL')
    _ = endpoint.port  # Validate the configured port before probing.
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={'Content-Type': 'application/json'})
    # A refusal must come from this endpoint, not a proxy or redirect target.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(req, timeout=timeout) as response:
        return json.load(response)


def _model_key(name):
    if not isinstance(name, str) or not name or any(c.isspace() for c in name):
        raise ValueError('无效的 Ollama 模型名')
    # A registry may include a port; only a colon after the last slash denotes a tag.
    return name if ':' in name.rsplit('/', 1)[-1] else name + ':latest'


def ollama_loaded_models(timeout=API_TIMEOUT):
    """Return resident names, or None for confirmed local refusal; raise if unknown."""
    try:
        result = _http_json(OLLAMA_URL + '/api/ps', timeout=timeout)
        if (not isinstance(result, dict) or 'error' in result
                or not isinstance(result.get('models'), list)):
            raise ValueError('models 字段不是有效列表')
        names = []
        for model in result['models']:
            if not isinstance(model, dict):
                raise ValueError('models 包含无效条目')
            name = model.get('model', model.get('name'))
            key = _model_key(name)
            if 'name' in model and _model_key(model['name']) != key:
                raise ValueError('模型条目中的 model 和 name 不一致')
            names.append(name)
        return names
    except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
        if confirmed_refusal(OLLAMA_URL, exc):
            return None
        raise SchedulerError(f'无法确认 Ollama /api/ps 状态: {exc}', code=2) from exc


def ollama_clear():
    """Read-only GPU admission check: confirmed absence or a valid empty /api/ps."""
    try:
        loaded = ollama_loaded_models()
    except SchedulerError as exc:
        print(f'[ollama] {exc}', file=sys.stderr)
        return False
    if loaded:
        print(f'[ollama] 拒绝切换，仍有驻留模型: {loaded}', file=sys.stderr)
        return False
    return True


def _set_residence(keep, deadline):
    try:
        result = _http_json(OLLAMA_URL + '/api/generate', {
            'model': OLLAMA_MODEL, 'prompt': '', 'keep_alive': keep, 'stream': False,
        }, timeout=_remaining(deadline, RECALL_TIMEOUT))
    except (OSError, HTTPException, ValueError) as exc:
        raise SchedulerError(f'Ollama /api/generate 请求失败: {exc}', code=2) from exc
    if not isinstance(result, dict) or result.get('done') is not True or 'error' in result:
        raise SchedulerError(f'Ollama /api/generate 未确认请求: {result!r}', code=2)


def do_release():
    """Unload only OLLAMA_MODEL and verify clearance; caller holds the GPU lock."""
    try:
        target = _model_key(OLLAMA_MODEL)
        deadline = time.monotonic() + RELEASE_TIMEOUT
        loaded = ollama_loaded_models(timeout=_remaining(deadline, API_TIMEOUT))
        _remaining(deadline, API_TIMEOUT)
        if loaded is None:
            print('[release] 已确认本机 Ollama 端口拒绝连接')
            return True
        others = [name for name in loaded if _model_key(name) != target]
        if others:
            raise SchedulerError(f'其他 Ollama 模型仍驻留，拒绝卸载或切换: {others}')
        if not loaded:
            print('[release] 已确认 Ollama 无驻留模型')
            return True
        _set_residence(0, deadline)
        while True:
            loaded = ollama_loaded_models(timeout=_remaining(deadline, API_TIMEOUT))
            _remaining(deadline, API_TIMEOUT)
            if loaded is None:
                raise SchedulerError('卸载后 Ollama 离线，无法验证卸载结果')
            if not loaded:
                print(f'[release] 已确认 {OLLAMA_MODEL} 卸载，Ollama 无驻留模型')
                return True
            others = [name for name in loaded if _model_key(name) != target]
            if others:
                raise SchedulerError(f'检测到其他 Ollama 模型仍驻留: {others}')
            _pause(deadline, 1)
    except (SchedulerError, ValueError) as exc:
        print(f'[release] {exc}', file=sys.stderr)
        return False


def _start_ollama(deadline):
    """Start only a confirmed absent, configured local Ollama endpoint."""
    endpoint = urlsplit(OLLAMA_URL)
    if (endpoint.scheme != 'http' or endpoint.hostname not in ('127.0.0.1', 'localhost', '::1')
            or endpoint.username is not None or endpoint.path or endpoint.query or endpoint.fragment):
        raise SchedulerError('仅能自动启动本机 HTTP Ollama，请检查 OLLAMA_URL', code=2)
    exe = next((path for path in (
        os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Programs', 'Ollama', 'ollama.exe'),
        r'C:\Program Files\Ollama\ollama.exe',
    ) if os.path.isabs(path) and os.path.isfile(path)), 'ollama')
    env = dict(os.environ, OLLAMA_HOST=OLLAMA_URL)
    flags = 0x00000008 if os.name == 'nt' else 0  # DETACHED_PROCESS
    try:
        process = subprocess.Popen([exe, 'serve'], env=env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=flags, start_new_session=os.name != 'nt')
    except OSError as exc:
        raise SchedulerError(f'Ollama 启动失败: {exc}', code=2) from exc
    start_deadline = min(deadline, time.monotonic() + OLLAMA_START_TIMEOUT)
    # The listener may not yet exist. A malformed reply or timeout is not absence.
    while True:
        loaded = ollama_loaded_models(timeout=_remaining(start_deadline, API_TIMEOUT))
        if loaded is not None:
            _remaining(start_deadline, API_TIMEOUT)
            return loaded
        if process.poll() is not None:
            raise SchedulerError('Ollama 启动进程已退出，服务仍未就绪', code=2)
        _pause(start_deadline, 1)


def _recall_keep(keep):
    keep = RECALL_KEEP if keep is None else keep
    if isinstance(keep, str):
        # Ollama accepts Go durations. Reject zero (including compound zero)
        # before stopping ComfyUI, as zero would request an unload instead.
        part = r'([0-9]+(?:\.[0-9]*)?|\.[0-9]+)(ns|us|µs|μs|ms|s|m|h)'
        match = re.fullmatch(r'([+-]?)((?:' + part + r')+)', keep)
        if match:
            ns_per_unit = {'h': 3600 * 10**9, 'm': 60 * 10**9, 's': 10**9,
                           'ms': 10**6, 'us': 1000, 'µs': 1000, 'μs': 1000, 'ns': 1}
            duration_ns = sum(int(Decimal(n) * ns_per_unit[unit])
                              for n, unit in re.findall(part, match[2]))
            if 0 < duration_ns < 2**63:
                return keep
        if keep == '-1':
            return -1
    elif type(keep) in (int, float) and (-2**31 < keep <= -1 or 1 <= keep < 2**31):
        return keep
    raise SchedulerError('回召需要有效且非零的 keep_alive，例如 30m、2h 或 -1')


def do_recall(keep=None):
    """Verify OLLAMA_MODEL is loaded; caller holds the lock and has stopped ComfyUI."""
    try:
        target = _model_key(OLLAMA_MODEL)
        keep = _recall_keep(keep)
        deadline = time.monotonic() + RECALL_TIMEOUT
        loaded = ollama_loaded_models(timeout=_remaining(deadline, API_TIMEOUT))
        if loaded is None:
            loaded = _start_ollama(deadline)
        if any(_model_key(name) == target for name in loaded):
            print(f'[recall] 已确认 {OLLAMA_MODEL} 已加载')
            return True
        if loaded:
            raise SchedulerError(f'其他 Ollama 模型仍驻留，拒绝回召: {loaded}')
        _set_residence(keep, deadline)
        while True:
            loaded = ollama_loaded_models(timeout=_remaining(deadline, API_TIMEOUT))
            _remaining(deadline, API_TIMEOUT)
            if loaded is None:
                raise SchedulerError('回召后 Ollama 离线，无法验证加载结果')
            if any(_model_key(name) == target for name in loaded):
                print(f'[recall] 已确认 {OLLAMA_MODEL} 已加载')
                return True
            _pause(deadline, 2)
    except (SchedulerError, ValueError) as exc:
        print(f'[recall] {exc}', file=sys.stderr)
        return False


def _read_workflow(workflow_path):
    try:
        with open(workflow_path, encoding='utf-8-sig') as workflow:
            prompt = json.load(workflow)
    except (OSError, ValueError) as exc:
        raise SchedulerError(f'无法读取工作流: {exc}') from exc
    if not isinstance(prompt, dict) or not prompt or not all(
            isinstance(node, dict) and isinstance(node.get('class_type'), str)
            and node['class_type'].strip() and isinstance(node.get('inputs'), dict)
            for node in prompt.values()):
        raise SchedulerError('需要 API 格式的工作流 JSON (包含 class_type 和 inputs)')
    return prompt


def _submit(prompt):
    try:
        response = _http_json(COMFY_URL + '/prompt', {'prompt': prompt}, timeout=30)
    except (OSError, HTTPException, ValueError) as exc:
        raise SchedulerError(f'ComfyUI 提交未确认: {exc}') from exc
    prompt_id = response.get('prompt_id') if isinstance(response, dict) else None
    if not isinstance(prompt_id, str) or not prompt_id.strip() or 'error' in response:
        raise SchedulerError(f'ComfyUI 未确认 prompt_id: {response!r}')
    print(f'[submit] prompt_id = {prompt_id}', flush=True)
    return prompt_id


def _wait_prompt(prompt_id, timeout):
    deadline = time.monotonic() + timeout
    path = '/history/' + quote(prompt_id, safe='')
    while True:
        try:
            full = _http_json(COMFY_URL + path, timeout=_remaining(deadline, API_TIMEOUT))
        except (OSError, HTTPException, ValueError) as exc:
            raise SchedulerError(f'无法确认 ComfyUI 生成状态: {exc}', code=2) from exc
        _remaining(deadline, API_TIMEOUT)
        if not isinstance(full, dict) or (full and prompt_id not in full):
            raise SchedulerError('ComfyUI history 响应无效', code=2)
        if prompt_id in full:
            entry = full[prompt_id]
            status = entry.get('status') if isinstance(entry, dict) else None
            if not isinstance(status, dict):
                raise SchedulerError('ComfyUI history 条目状态无效', code=2)
            if status.get('status_str') == 'error':
                print(f'[run] ComfyUI 生成失败: {status!r}', file=sys.stderr)
                return False
            if status.get('status_str') == 'success' and status.get('completed') is True:
                return True
            raise SchedulerError(f'ComfyUI history 条目不是已知的终态: {status!r}', code=2)
        _pause(deadline, POLL_INTERVAL)


def _timeout_or_default(timeout):
    timeout = WAIT_TIMEOUT if timeout is None else timeout
    if type(timeout) is not int or timeout <= 0:
        raise SchedulerError('timeout 必须为正整数')
    return timeout


def do_wait(timeout=None):
    """Read-only queue observation, not proof of any prompt's completion."""
    deadline = time.monotonic() + _timeout_or_default(timeout)
    while time.monotonic() < deadline:
        state = comfy_state()
        if state == 'idle':
            return time.monotonic() < deadline
        if state != 'busy':
            raise SchedulerError(f'无法确认 ComfyUI 队列可用 ({state})', code=2)
        time.sleep(min(POLL_INTERVAL, max(0, deadline - time.monotonic())))
    return False


def _stop_and_recall(keep=None):
    keep = _recall_keep(keep)  # Validate before taking an otherwise idle service offline.
    require_comfy_safe()
    if not stop_comfy_if_idle():
        raise SchedulerError('未能安全停止并确认 ComfyUI 离线，未执行回召', code=2)
    if not do_recall(keep):
        raise SchedulerError('未确认 Ollama 模型回召')


def do_run(workflow_path, timeout=None):
    """Hold one GPU session for the entire handoff, generation and verified recall."""
    prompt = _read_workflow(workflow_path)
    timeout = _timeout_or_default(timeout)
    keep = _recall_keep(None)
    with gpu_session():
        require_comfy_safe()
        if not do_release():
            raise SchedulerError('未确认 Ollama 已释放显存，未启动生成')
        if not ensure_comfy_started() or require_comfy_safe() != 'idle':
            raise SchedulerError('未确认 ComfyUI 就绪，未提交工作流', code=2)
        # ComfyUI startup may take time; independently used Ollama may have reloaded.
        if not ollama_clear():
            raise SchedulerError('未确认 Ollama 无驻留模型，未提交工作流')
        prompt_id = _submit(prompt)
        # In particular, no finally-recall on an ambiguous submission, timeout, or
        # invalid history: generation may still be running or about to start.
        succeeded = _wait_prompt(prompt_id, timeout)
        _stop_and_recall(keep)
        if not succeeded:
            raise SchedulerError(f'生成失败 (prompt_id={prompt_id})，Ollama 已回召')
        print(f'[run] 已确认生成完成并回召 Ollama: prompt_id = {prompt_id}')
        return prompt_id


def gpu_used_mib():
    try:
        result = subprocess.run(
            ['nvidia-smi', '--query-gpu=memory.used', '--format=csv,noheader,nounits'],
            capture_output=True, timeout=10, creationflags=NO_WINDOW, check=True)
        return int(result.stdout.splitlines()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def do_status():
    gpu = gpu_used_mib()
    print(f'GPU 显存使用: {gpu} MiB' if gpu is not None else 'GPU 显存使用: 未知')
    print(f'ComfyUI: {comfy_state()}')
    try:
        loaded = ollama_loaded_models()
        state = '离线' if loaded is None else f'已加载模型: {loaded}'
    except SchedulerError as exc:
        state = f'未知 ({exc})'
    print(f'Ollama: {state}')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Ollama ↔ ComfyUI 显存调度器')
    sub = parser.add_subparsers(dest='cmd')
    sub.add_parser('status', help='当前状态快照')
    sub.add_parser('release', help='手动释放 Ollama 模型，不保留 GPU 锁')
    recall = sub.add_parser('recall', help='安全停止 ComfyUI 后回召 Ollama 模型')
    recall.add_argument('--keep', default=None, help=f'keep_alive 时长 (默认 {RECALL_KEEP})')
    submit = sub.add_parser('submit', help='已停用；请使用 run')
    submit.add_argument('--workflow', required=True)
    wait = sub.add_parser('wait', help='只读观察 ComfyUI 队列')
    wait.add_argument('--timeout', type=int, default=None)
    run = sub.add_parser('run', help='在同一 GPU 锁中释放、生成并回召')
    run.add_argument('--workflow', required=True, help='API 格式工作流 JSON 路径')
    run.add_argument('--timeout', type=int, default=None,
                     help=f'生成等待期限，单位为秒 (默认 {WAIT_TIMEOUT})')
    args = parser.parse_args(argv)
    try:
        if args.cmd is None:
            parser.print_help()
        elif args.cmd == 'status':
            do_status()
        elif args.cmd == 'wait':
            if not do_wait(args.timeout):
                raise SchedulerError('等待 ComfyUI 空闲超时', code=3)
            print('[wait] ComfyUI 队列空闲')
        elif args.cmd == 'submit':
            raise SchedulerError('独立 submit 已禁用；请使用 run --workflow ... 以在同一 GPU 锁下切换及生成')
        elif args.cmd == 'run':
            do_run(args.workflow, args.timeout)
        else:
            with gpu_session():
                if args.cmd == 'release':
                    require_comfy_safe()
                    if not do_release():
                        raise SchedulerError('未确认 Ollama 已释放显存')
                elif args.cmd == 'recall':
                    _stop_and_recall(args.keep)
        return 0
    except GpuBusy as exc:
        print(f'[{args.cmd}] {exc}', file=sys.stderr)
        return 4
    except SchedulerError as exc:
        print(f'[{args.cmd}] {exc}', file=sys.stderr)
        return exc.code
    except OSError as exc:
        print(f'[{args.cmd}] 系统操作失败: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    sys.exit(main())
