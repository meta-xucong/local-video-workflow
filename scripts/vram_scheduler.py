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
import ntpath
import os
import re
import subprocess
import sys
import time
import urllib.request
import socket
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit

from gpu_coordination import (
    COMFY_URL, NO_WINDOW, OLLAMA_URL, GpuBusy, comfy_state, confirmed_refusal,
    gpu_session, require_comfy_safe, stop_comfy_if_idle,
    gpu_free_mib, other_comfy_processes_present,
)

OLLAMA_MODEL = os.environ.get('OLLAMA_MODEL', 'qwen4-uncensored:latest')
RECALL_KEEP = os.environ.get('VRAM_RECALL_KEEP', '30m')
WAIT_TIMEOUT = int(os.environ.get('VRAM_WAIT_TIMEOUT', '3600'))
POLL_INTERVAL = max(1, int(os.environ.get('VRAM_POLL_INTERVAL', '3')))
API_TIMEOUT = 4
RELEASE_TIMEOUT = 180
RELEASE_RETRY_INTERVAL = 5
RECALL_TIMEOUT = 120
OLLAMA_START_TIMEOUT = 20


class SchedulerError(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


class ComfyAdmissionError(SchedulerError):
    """A structured rejection from the guarded route before queue insertion."""

    def __init__(self, status, payload):
        super().__init__(f'ComfyUI 拒绝工作流: {payload["error"]["message"]}', code=4)
        self.status = status
        self.payload = payload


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


def _ollama_model_snapshot(timeout=API_TIMEOUT):
    """Return (name, size_vram) pairs, or None for confirmed local refusal."""
    try:
        result = _http_json(OLLAMA_URL + '/api/ps', timeout=timeout)
        if (not isinstance(result, dict) or 'error' in result
                or not isinstance(result.get('models'), list)):
            raise ValueError('models 字段不是有效列表')
        models = []
        for model in result['models']:
            if not isinstance(model, dict):
                raise ValueError('models 包含无效条目')
            name = model.get('model', model.get('name'))
            key = _model_key(name)
            if 'name' in model and _model_key(model['name']) != key:
                raise ValueError('模型条目中的 model 和 name 不一致')
            models.append((name, model.get('size_vram')))
        return models
    except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
        if confirmed_refusal(OLLAMA_URL, exc):
            return None
        raise SchedulerError(f'无法确认 Ollama /api/ps 状态: {exc}', code=2) from exc


def ollama_loaded_models(timeout=API_TIMEOUT):
    """Return loaded names for admission/release; CPU-only models still count."""
    models = _ollama_model_snapshot(timeout)
    return None if models is None else [name for name, _ in models]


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


def _require_managed_ollama_endpoint():
    """Only manage the current user's supported IPv4 loopback Ollama listener."""
    if OLLAMA_URL != 'http://127.0.0.1:11434':
        raise SchedulerError('GPU 互斥仅支持当前用户的 http://127.0.0.1:11434 Ollama 服务', code=2)


def _ollama_install_root(local_app_data):
    if not os.path.isabs(local_app_data):
        raise SchedulerError('无法确认当前用户的 Ollama 安装路径', code=2)
    return os.path.join(os.path.normpath(local_app_data), 'Programs', 'Ollama')


def _ollama_windows_query(command, deadline):
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
                            capture_output=True, timeout=_remaining(deadline, 10),
                            creationflags=NO_WINDOW, check=True)
    return result.stdout.decode('utf-8-sig').strip()


def _ollama_process_present():
    """Detect server/model processes independently of endpoint ownership."""
    try:
        result = subprocess.run(
            ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
             "@(Get-Process -ErrorAction Stop | Where-Object { $_.ProcessName -in @('ollama','llama-server') }).Count"],
            capture_output=True, timeout=10, creationflags=NO_WINDOW, check=True)
        return int(result.stdout.decode('ascii').strip()) > 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _ollama_port_free():
    """Require the exact managed endpoint and prove exclusive IPv4 bind availability."""
    try:
        _require_managed_ollama_endpoint()
    except SchedulerError:
        return False
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == 'nt':
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind(('127.0.0.1', 11434))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _managed_ollama_listener(deadline):
    """Identify the sole listener and reject foreign or detached Ollama processes."""
    command = r'''$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$l=@(Get-NetTCPConnection -LocalPort 11434 -State Listen)
if ($l.Count -ne 1 -or $l[0].LocalAddress -ne '127.0.0.1') { throw 'ambiguous listener' }
$me=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$items=@(Get-CimInstance Win32_Process -Filter "Name='ollama.exe' OR Name='llama-server.exe'")
$out=@(foreach ($p in $items) {
  $owner=Invoke-CimMethod -InputObject $p -MethodName GetOwnerSid
  [pscustomobject]@{pid=[int]$p.ProcessId; ppid=[int]$p.ParentProcessId; exe=$p.ExecutablePath;
    cmd=$p.CommandLine; created=$p.CreationDate.ToUniversalTime().Ticks.ToString();
    sameUser=($owner.ReturnValue -eq 0 -and $owner.Sid -eq $me)}
})
$local=[Environment]::GetFolderPath('LocalApplicationData')
$id=[int]$l[0].OwningProcess
$p=Get-Process -Id $id
$null=$p.Handle
$started=$p.StartTime.ToUniversalTime().Ticks.ToString()
@{listener=$id; started=$started; processes=$out; localAppData=$local} | ConvertTo-Json -Depth 4 -Compress'''
    try:
        _require_managed_ollama_endpoint()
        snapshot = json.loads(_ollama_windows_query(command, deadline))
        root = _ollama_install_root(snapshot['localAppData'])
        pid = snapshot['listener']
        processes = snapshot['processes']
        listeners = [item for item in processes if item['pid'] == pid]
        if type(pid) is not int or pid <= 0 or len(listeners) != 1:
            return None
        listener = listeners[0]
        if abs(int(snapshot['started']) - int(listener['created'])) > 9:
            return None
        expected = os.path.join(root, 'ollama.exe')
        expected_worker = os.path.join(root, 'lib', 'ollama', 'llama-server.exe')
        exe = listener['exe']
        if os.path.normcase(os.path.normpath(exe)) != os.path.normcase(expected):
            return None
        # Parse the executable separately: quoting is required for paths with
        # whitespace, and no switches or other arguments are permitted.
        match = re.fullmatch(r'(?:"([^"\r\n]+)"|([^\s"]+))[ \t]+serve',
                             listener['cmd'] or '', re.I)
        if (not match or ntpath.normcase(ntpath.normpath(match.group(1) or match.group(2)))
                != ntpath.normcase(ntpath.normpath(exe))):
            return None
        for item in processes:
            if item['sameUser'] is not True or int(item['created']) <= 0:
                return None
            if item is not listener and (
                    os.path.normcase(os.path.normpath(item['exe'])) != os.path.normcase(expected_worker)
                    or item['ppid'] != pid or int(item['created']) < int(listener['created'])):
                return None
        return listener
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, SchedulerError):
        return None


def _stop_ollama_after_release(listener, deadline):
    """Stop the captured listener after unload; independently verify every worker exits."""
    if ollama_loaded_models(timeout=_remaining(deadline, API_TIMEOUT)) != []:
        raise SchedulerError('停止前 Ollama 驻留列表已变化')
    # A worker can exit between the CIM snapshot and its owner query.
    # Retry identity reads while the original listener is still plausible.
    for _ in range(6):
        current = _managed_ollama_listener(deadline)
        if current is not None:
            # Ollama may be supervised and restart its loopback listener while
            # unloading a model. _managed_ollama_listener has already proved the
            # replacement is the sole, same-user, managed listener, so refresh
            # the identity instead of treating a legitimate restart as a foreign
            # process. The current PID is the one that must be stopped.
            listener = current
            break
        _pause(deadline, 0.5)
    else:
        raise SchedulerError('停止前无法验证 Ollama 监听进程身份')
    pid = int(listener['pid'])
    created = int(listener['created'])
    command = f'''$ErrorActionPreference='Stop'
$p=Get-Process -Id {pid}
$null=$p.Handle
if ([math]::Abs($p.StartTime.ToUniversalTime().Ticks - {created}L) -gt 9) {{ throw 'listener identity changed' }}
$l=@(Get-NetTCPConnection -LocalPort 11434 -State Listen)
if ($l.Count -ne 1 -or $l[0].LocalAddress -ne '127.0.0.1' -or $l[0].OwningProcess -ne {pid}) {{ throw 'listener changed' }}
$p.Kill()
if (-not $p.WaitForExit(5000)) {{ throw 'listener exit timed out' }}'''
    subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
                   capture_output=True, timeout=_remaining(deadline, 10), creationflags=NO_WINDOW, check=True)
    while time.monotonic() < deadline:
        try:
            current = ollama_loaded_models(timeout=_remaining(deadline, API_TIMEOUT))
        except SchedulerError as exc:
            # Windows may reset an in-flight /api/ps while the stopped listener
            # exits. Retry only the read, and still require an explicit refusal.
            cause = exc.__cause__
            if not isinstance(getattr(cause, 'reason', cause), ConnectionResetError):
                raise
        else:
            if current is not None:
                # The managed shutdown has returned. A responding Ollama API
                # at this point may be a competing or restarted service.
                return False
            if _ollama_port_free() and _ollama_process_present() is False:
                return True
        _pause(deadline, 1)
    return False


def _require_release_target(loaded, target):
    """Only an empty snapshot or exactly one target is safe to mutate."""
    if not isinstance(loaded, list) or (loaded and (
            len(loaded) != 1 or _model_key(loaded[0]) != target)):
        raise SchedulerError(f'Ollama 驻留列表不是空载或唯一目标模型，拒绝卸载: {loaded!r}')


def do_release(*, on_error=None):
    """Bounded unload retries; stop service only after observed empty residency."""
    started = time.monotonic()
    attempts = 0
    loaded = None
    snapshot_current = False
    try:
        from comfy_interlock import require_managed_guard
        require_managed_guard()
        _require_managed_ollama_endpoint()
        target = _model_key(OLLAMA_MODEL)
        deadline = time.monotonic() + RELEASE_TIMEOUT
        loaded = ollama_loaded_models(timeout=_remaining(deadline, API_TIMEOUT))
        snapshot_current = True
        _remaining(deadline, API_TIMEOUT)
        if loaded is None:
            if not _ollama_port_free() or _ollama_process_present() is not False:
                raise SchedulerError('Ollama API 不可用但 listener/进程状态未确认，拒绝加载 ComfyUI 模型')
            free = gpu_free_mib()
            if free is None or free < 27000:
                raise SchedulerError(f'Ollama 端口拒绝连接但物理显存空余不足/未知 ({free} MiB)；拒绝启动其他模型')
            print(f'[release] 已确认 Ollama 端口拒绝连接，物理显存空余 {free} MiB')
            return True
        _require_release_target(loaded, target)
        listener = _managed_ollama_listener(deadline)
        if listener is None:
            raise SchedulerError('无法确认 Ollama 监听进程归属，拒绝卸载')
        if not loaded:
            if not _stop_ollama_after_release(listener, deadline):
                raise SchedulerError('Ollama 无模型但服务/进程仍可用，无法建立排他模型互斥')
            free = gpu_free_mib()
            if free is None or free < 27000:
                raise SchedulerError(f'Ollama 服务退出后物理显存空余不足/未知 ({free} MiB)')
            print(f'[release] 已确认 Ollama 无驻留模型、服务退出，显存空余 {free} MiB')
            return True
        if _managed_ollama_listener(deadline) != listener:
            raise SchedulerError('Ollama 监听进程已变化，拒绝卸载')
        _remaining(deadline, API_TIMEOUT)
        attempts += 1
        snapshot_current = False
        _set_residence(0, deadline)
        next_unload = time.monotonic() + RELEASE_RETRY_INTERVAL
        while True:
            snapshot_current = False
            loaded = ollama_loaded_models(timeout=_remaining(deadline, API_TIMEOUT))
            snapshot_current = True
            _remaining(deadline, API_TIMEOUT)
            if loaded is None:
                raise SchedulerError('卸载后 Ollama 离线，无法验证卸载结果')
            _require_release_target(loaded, target)
            if not loaded:
                if not _stop_ollama_after_release(listener, deadline):
                    raise SchedulerError('Ollama 模型已卸载但服务/进程仍存活，拒绝启动 ComfyUI')
                free = gpu_free_mib()
                if free is None or free < 27000:
                    raise SchedulerError(f'Ollama 服务退出后物理显存空余不足/未知 ({free} MiB)')
                print(f'[release] 已确认 {OLLAMA_MODEL} 卸载、Ollama 服务退出，显存空余 {free} MiB')
                return True
            current_listener = _managed_ollama_listener(deadline)
            if current_listener is None:
                raise SchedulerError('卸载轮询期间无法确认 Ollama 监听进程身份')
            # A managed Ollama restart can replace the PID while /api/ps still
            # reports the target model. Accept only the newly revalidated managed
            # listener and continue polling its residency; reject ambiguity.
            listener = current_listener
            if time.monotonic() >= next_unload:
                _remaining(deadline, API_TIMEOUT)
                # A completing request can renew residency after our first unload.
                # Reassert only a positively acknowledged, target-only operation.
                # A timeout/unknown reply aborts; never blindly replay that mutation.
                attempts += 1
                snapshot_current = False
                _set_residence(0, deadline)
                print(f'[release] 目标仍驻留，已确认第 {attempts} 次卸载请求；'
                      f'elapsed={time.monotonic() - started:.1f}s', file=sys.stderr)
                next_unload = time.monotonic() + RELEASE_RETRY_INTERVAL
            _pause(deadline, 1)
    except (SchedulerError, GpuBusy, OSError, subprocess.SubprocessError, ValueError) as exc:
        detail = (f'[release] {exc}; elapsed={time.monotonic() - started:.1f}s; '
                  f'unload_attempts={attempts}; last_loaded={loaded!r}; '
                  f'snapshot_current={snapshot_current}. '
                  '请暂停其他 Qwen4 推理/压缩请求后再通过受管流程恢复；仅在确认空载后停止服务。')
        if on_error is None:
            print(detail, file=sys.stderr)
        else:
            on_error(detail)
        return False


def _start_ollama(deadline):
    """Start only a confirmed absent, configured local Ollama endpoint."""
    _require_managed_ollama_endpoint()
    try:
        local_app_data = _ollama_windows_query(
            "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
            "[Console]::Write([Environment]::GetFolderPath('LocalApplicationData'))", deadline)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise SchedulerError('无法查询当前用户的 Ollama 安装路径', code=2) from exc
    exe = os.path.join(_ollama_install_root(local_app_data), 'ollama.exe')
    if not os.path.isfile(exe):
        raise SchedulerError('未找到当前用户的 Ollama 安装', code=2)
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
        if process.poll() is not None:
            raise SchedulerError('Ollama 启动进程已退出，服务仍未就绪', code=2)
        try:
            loaded = _ollama_model_snapshot(timeout=_remaining(start_deadline, API_TIMEOUT))
        except SchedulerError as exc:
            if not _is_transient_ollama_probe_error(exc):
                raise
        else:
            if loaded is not None:
                _remaining(start_deadline, API_TIMEOUT)
                listener = _managed_ollama_listener(deadline)
                if not listener or process.poll() is not None or listener['pid'] != process.pid:
                    raise SchedulerError('已响应的 Ollama 服务不是刚启动的受管进程', code=2)
                return loaded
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


def _is_transient_ollama_probe_error(exc):
    """Recognize direct or urllib-wrapped timeouts from the /api/ps probe."""
    cause = exc.__cause__
    return isinstance(getattr(cause, 'reason', cause), TimeoutError)


def _probe_ollama_loaded(deadline):
    """Retry only temporary /api/ps timeouts within the active recall deadline."""
    while True:
        try:
            return _ollama_model_snapshot(timeout=_remaining(deadline, API_TIMEOUT))
        except SchedulerError as exc:
            if not _is_transient_ollama_probe_error(exc):
                raise
            _pause(deadline, 1)


def _require_comfy_offline():
    if comfy_state() != 'offline' or other_comfy_processes_present() is not False:
        raise SchedulerError('未确认 ComfyUI 离线且工作进程全部退出，无法安全回召')


def _recall_target_vram(loaded, target):
    """Return GPU bytes for the sole target, or None for an empty snapshot."""
    if not isinstance(loaded, list):
        raise SchedulerError('无法确认 Ollama 驻留列表')
    if loaded == []:
        return None
    if len(loaded) != 1 or _model_key(loaded[0][0]) != target:
        raise SchedulerError(f'Ollama 驻留列表不是唯一目标模型，无法安全回召: {[name for name, _ in loaded]}')
    _, size_vram = loaded[0]
    if type(size_vram) is not int or size_vram < 0:
        raise SchedulerError('Ollama /api/ps 未返回有效的 size_vram，无法确认目标模型 GPU 驻留')
    if size_vram == 0:
        raise SchedulerError('目标模型仅驻留在 CPU (size_vram=0)，无法确认 GPU 回召')
    return size_vram


def _require_recall_headroom():
    free = gpu_free_mib()
    if free is None or free < 27000:
        raise SchedulerError(f'加载 Qwen4 前物理显存空余不足/未知 ({free} MiB)，拒绝加载')


def do_recall(keep=None, *, on_error=None):
    """Verify ComfyUI teardown and the exclusive residency of the Ollama target."""
    try:
        _require_managed_ollama_endpoint()
        target = _model_key(OLLAMA_MODEL)
        keep = _recall_keep(keep)
        _require_comfy_offline()
        deadline = time.monotonic() + RECALL_TIMEOUT
        loaded = _probe_ollama_loaded(deadline)
        if loaded is None:
            if not _ollama_port_free() or _ollama_process_present() is not False:
                raise SchedulerError('回召前 Ollama 端口/进程状态异常，拒绝启动模型')
            _require_recall_headroom()
            _require_comfy_offline()
            loaded = _start_ollama(deadline)
        listener = _managed_ollama_listener(deadline)
        if listener is None:
            raise SchedulerError('无法确认 Ollama 监听进程归属，拒绝回召')
        resident_vram = _recall_target_vram(loaded, target)
        if resident_vram is None:
            _require_recall_headroom()
        else:
            free = gpu_free_mib()
            if free is None or free < 3000:
                raise SchedulerError(f'{OLLAMA_MODEL} 已列为驻留但物理显存状态异常 ({free} MiB)')
        _require_comfy_offline()
        current_listener = _managed_ollama_listener(deadline)
        if current_listener is None:
            raise SchedulerError('无法确认受管 Ollama 监听进程，拒绝加载或续租')
        listener = current_listener
        # An empty /api/generate request refreshes keep_alive even for a loaded model.
        _set_residence(keep, deadline)
        while True:
            loaded = _probe_ollama_loaded(deadline)
            if loaded is None:
                raise SchedulerError('回召后 Ollama 离线，无法验证加载结果')
            resident_vram = _recall_target_vram(loaded, target)
            if resident_vram is not None:
                break
            _pause(deadline, 2)
        free = gpu_free_mib()
        if free is None or free < 3000:
            raise SchedulerError(f'{OLLAMA_MODEL} 已列为驻留但物理显存状态异常 ({free} MiB)')
        _require_comfy_offline()
        if _managed_ollama_listener(deadline) is None:
            raise SchedulerError('无法确认受管 Ollama 监听进程，无法确认回召结果')
        print(f'[recall] 已确认 {OLLAMA_MODEL} GPU 驻留 (size_vram={resident_vram} 字节)，'
              f'ComfyUI 离线，空余显存 {free} MiB')
        return True
    except (SchedulerError, ValueError) as exc:
        if on_error is None:
            print(f'[recall] {exc}', file=sys.stderr)
        else:
            on_error(f'[recall] {exc}')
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


def _submit(prompt, *, minimum_free_mib=27_000, fresh_ticket=False, metadata=None):
    from uuid import uuid4

    from gpu_coordination import TICKET_FILE, _write_gpu_ticket, gpu_submission_fence
    from gpu_handoff import (mark_submission_started, mark_submission_terminal,
                             confirmed_admission_rejection)
    from gpu_render import check_submit

    prompt_id = str(uuid4())
    try:
        payload = dict(metadata or {}, prompt=prompt, prompt_id=prompt_id)
        data = json.dumps(payload).encode('utf-8')
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    except (OSError, TypeError, ValueError) as exc:
        raise SchedulerError(f'无法准备 ComfyUI 提交: {exc}') from exc
    try:
        with gpu_submission_fence():
            check_submit(minimum_free_mib=minimum_free_mib)
            ticket = _write_gpu_ticket() if fresh_ticket else TICKET_FILE.read_text(encoding='ascii').strip()
            try:
                if not ticket:
                    raise ValueError('GPU 提交凭证为空')
                req = urllib.request.Request(COMFY_URL + '/prompt', data=data,
                    headers={'Content-Type': 'application/json', 'X-DSH-GPU-Ticket': ticket})
                mark_submission_started(prompt_id)  # Retain the ID even if the POST response is lost.
                with opener.open(req, timeout=30) as response:
                    result = json.load(response)
            except HTTPError as exc:
                with exc:
                    if exc.code != 400:
                        raise
                    body = exc.read(1024 * 1024 + 1)
                    detail = json.loads(body) if len(body) <= 1024 * 1024 else None
                # Only a verified pre-enqueue validation rejection is terminal.
                if confirmed_admission_rejection(exc.code, detail):
                    mark_submission_terminal(prompt_id)
                    raise ComfyAdmissionError(exc.code, detail) from exc
                raise
            finally:
                if fresh_ticket:
                    TICKET_FILE.unlink(missing_ok=True)
    except (OSError, HTTPException, ValueError) as exc:
        raise SchedulerError(f'ComfyUI 提交未确认: {exc}') from exc
    if not isinstance(result, dict) or result.get('prompt_id') != prompt_id or 'error' in result:
        raise SchedulerError(f'ComfyUI 未确认 prompt_id: {result!r}')
    print(f'[submit] prompt_id = {prompt_id}', flush=True)
    return result if fresh_ticket else prompt_id


def _wait_prompt(prompt_id, timeout):
    from gpu_handoff import mark_submission_terminal, terminal_history_result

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
            terminal = terminal_history_result(full, prompt_id)
            if terminal == 'error':
                mark_submission_terminal(prompt_id)
                raise SchedulerError(f'ComfyUI 生成失败 (prompt_id={prompt_id}): {status!r}')
            if terminal == 'success':
                mark_submission_terminal(prompt_id)
                return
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
    if require_comfy_safe() == 'idle' and not stop_comfy_if_idle():
        raise SchedulerError('未能安全停止并确认 ComfyUI 离线，未执行回召', code=2)
    if not do_recall(keep):
        raise SchedulerError('未确认 Ollama 模型回召')


def do_run(workflow_path, timeout=None):
    """Use the shared GPU handoff for legacy raw API workflow generation."""
    from gpu_render import run_render

    prompt = _read_workflow(workflow_path)
    timeout = _timeout_or_default(timeout)
    _recall_keep(None)  # Reject invalid configuration before any GPU mutation.

    def generate():
        prompt_id = _submit(prompt)
        _wait_prompt(prompt_id, timeout)
        return prompt_id

    prompt_id, code = run_render(generate, tracks_submission=True)
    if code:
        raise SchedulerError('未确认生成成功并安全回召 Ollama，请检查上方错误和控制台', code=code)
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
    reconcile = sub.add_parser('reconcile', help='根据提交记录和受管 ComfyUI 核实上次提交')
    reconcile.add_argument('--prompt-id', help='若提供，则必须与当前事务记录的 UUID 一致')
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
        elif args.cmd == 'reconcile':
            from gpu_handoff import reconcile_submission

            with gpu_session():
                state = reconcile_submission(args.prompt_id)
            print(json.dumps(state, ensure_ascii=False, sort_keys=True))
        elif args.cmd == 'run':
            do_run(args.workflow, args.timeout)
        else:
            from gpu_handoff import require_reconciled_submission

            with gpu_session():
                require_reconciled_submission()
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
    # gpu_render imports this module by name and must see the same SchedulerError.
    sys.modules['vram_scheduler'] = sys.modules[__name__]
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    sys.exit(main())
