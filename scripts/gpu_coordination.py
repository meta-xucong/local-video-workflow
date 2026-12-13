"""Conservative single-GPU admission for cooperating local entry points."""
from contextlib import ExitStack, contextmanager
import errno
import json
import os
import secrets
from pathlib import Path
import subprocess
from threading import local
import time
from http.client import HTTPException
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# Never infer local service absence from a proxy or redirected destination.
open_api = build_opener(ProxyHandler({}), NoRedirect()).open

COMFY_URL = os.environ.get('COMFYUI_URL', 'http://127.0.0.1:8188').rstrip('/')
OLLAMA_URL = os.environ.get('OLLAMA_URL', 'http://127.0.0.1:11434').rstrip('/')
COMFY_TASK_NAME = 'ComfyUI_H3'
LOCK_FILE = Path.home() / '.dsh' / 'local-video-gpu.lock'
TICKET_FILE = Path.home() / '.dsh' / 'local-video-gpu.ticket'
NO_WINDOW = 0x08000000 if os.name == 'nt' else 0


class GpuBusy(Exception):
    """Another operation holds the GPU, or the current owner is not safe to disturb."""


def _lock_handle(handle):
    if os.name == 'nt':
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _lock_conflict(exc):
    return exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)


def _lock_status(path):
    try:
        with path.open('r+b') as handle:
            try:
                _lock_handle(handle)
            except OSError as exc:
                return 'busy' if _lock_conflict(exc) else 'unknown'
    except FileNotFoundError:
        return 'free'
    except OSError:
        return 'unknown'
    return 'free'


def _submission_lock_path():
    return LOCK_FILE.with_suffix('.submission.lock')


def gpu_lock_status():
    """Include a delegated operation which can outlive its parent lease."""
    fence = _submission_lock_path()
    try:
        # All primary-lock probes take the fence, including on legacy installs.
        with _exclusive_lock(fence):
            return _lock_status(LOCK_FILE)
    except FileNotFoundError:
        return 'free' if not LOCK_FILE.exists() else 'unknown'
    except GpuBusy:
        return 'busy'
    except OSError:
        return 'unknown'


@contextmanager
def _exclusive_lock(path, *, create=True):
    flags = os.O_RDWR | getattr(os, 'O_BINARY', 0)
    fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    with os.fdopen(fd, 'r+b', buffering=0) as handle:
        try:
            _lock_handle(handle)
        except OSError as exc:
            if _lock_conflict(exc):
                raise GpuBusy('GPU 由另一操作占用，未执行切换') from exc
            raise
        yield handle


def gpu_lock_held_by_current_process():
    """Require the capability inherited from the process holding the GPU lock."""
    if getattr(_delegated, 'pid', None) == os.getpid():
        return True
    if not os.environ.get('LOCAL_VIDEO_GPU_LEASE'):
        return False
    try:
        with _exclusive_lock(_submission_lock_path(), create=False):
            return _session_lease_matches()
    except (GpuBusy, OSError):
        return False


def _session_lease_matches():
    # Every primary-lock probe uses the fence, so a transient probe cannot be
    # mistaken for a live session owning an old lease.
    lease = os.environ.get('LOCAL_VIDEO_GPU_LEASE')
    if not lease or _lock_status(LOCK_FILE) != 'busy':
        return False
    try:
        with LOCK_FILE.open('rb', buffering=0) as handle:
            handle.seek(1)
            return secrets.compare_digest(handle.read(32), lease.encode('ascii'))
    except (OSError, ValueError):
        return False


_delegated = local()


@contextmanager
def gpu_submission_fence():
    """Keep a delegated operation's GPU admission alive if its parent exits."""
    depth = getattr(_delegated, 'depth', 0)
    if depth:
        _delegated.depth = depth + 1
        try:
            yield
        finally:
            _delegated.depth -= 1
        return
    with _exclusive_lock(_submission_lock_path()):
        if not _session_lease_matches():
            raise GpuBusy('父级 GPU 租约已失效，未执行生成')
        _delegated.pid = os.getpid()
        _delegated.depth = 1
        try:
            yield
        finally:
            _delegated.depth = 0
            _delegated.pid = None


@contextmanager
def gpu_session():
    """Kernel lock released even on process exit. Never delete/replace its backing file."""
    if getattr(_delegated, 'depth', 0):
        raise GpuBusy('子 GPU 操作不能创建嵌套会话')
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as session:
        # Serialize ownership changes with child admission. Publish the new
        # lease before any child can test it against the newly held lock.
        with _exclusive_lock(_submission_lock_path()):
            handle = session.enter_context(_exclusive_lock(LOCK_FILE))
            lease = secrets.token_hex(16)
            handle.seek(1)
            handle.truncate(1)
            handle.write(lease.encode('ascii'))
            handle.flush()
        previous = os.environ.get('LOCAL_VIDEO_GPU_LEASE')
        os.environ['LOCAL_VIDEO_GPU_LEASE'] = lease
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop('LOCAL_VIDEO_GPU_LEASE', None)
            else:
                os.environ['LOCAL_VIDEO_GPU_LEASE'] = previous


def read_json(base, endpoint):
    with open_api(base + endpoint, timeout=4) as response:
        return json.load(response)


def confirmed_refusal(base, exc):
    """Only an explicit loopback connection refusal is evidence of absence."""
    try:
        return (urlsplit(base).hostname in ('127.0.0.1', '::1', 'localhost')
                and isinstance(getattr(exc, 'reason', exc), ConnectionRefusedError))
    except ValueError:
        return False


def _task_state():
    try:
        result = subprocess.run([
            'powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
            f"(Get-ScheduledTask -TaskPath '\\' -TaskName '{COMFY_TASK_NAME}' -ErrorAction Stop).State.ToString()"
        ], capture_output=True, timeout=8, creationflags=NO_WINDOW, check=True)
        return result.stdout.decode('ascii', errors='replace').strip()
    except (OSError, subprocess.SubprocessError):
        return None


def comfy_snapshot():
    try:
        queue = read_json(COMFY_URL, '/queue')
        running, pending = queue['queue_running'], queue['queue_pending']
        if isinstance(running, list) and isinstance(pending, list):
            return ('busy' if running or pending else 'idle',
                    {'running': len(running), 'pending': len(pending)})
    except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
        if (COMFY_URL == 'http://127.0.0.1:8188' and confirmed_refusal(COMFY_URL, exc)
                and _task_state() in ('Ready', 'Disabled')):
            return 'offline', None
    return 'unknown', None


def comfy_state():
    return comfy_snapshot()[0]


def require_comfy_safe():
    state = comfy_state()
    if state not in ('idle', 'offline'):
        raise GpuBusy(f'ComfyUI 队列繁忙或状态未知 ({state})，未执行切换')
    return state


def _task_action(action):
    if COMFY_URL != 'http://127.0.0.1:8188':
        return False  # The scheduled task only owns the default local listener.
    try:
        result = subprocess.run(['schtasks', action, '/TN', COMFY_TASK_NAME],
                                capture_output=True, timeout=15, creationflags=NO_WINDOW)
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_comfy_started(timeout=180):
    state = comfy_state()
    if state == 'idle':
        return True
    if state != 'offline' or not _task_action('/Run'):
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = comfy_state()
        if state == 'idle':
            return True
        if state == 'busy':
            return False
        time.sleep(2)
    return False


def ollama_loaded_models(timeout=4):
    """Return resident Ollama model records; None means explicit local refusal only."""
    from vram_scheduler import ollama_loaded_models as _loaded, SchedulerError
    try:
        return _loaded(timeout=timeout)
    except SchedulerError:
        return False  # Unknown is distinct from an empty list.


def _ollama_empty():
    loaded = ollama_loaded_models()
    return loaded == [] or loaded is None


def gpu_free_mib():
    """Return physical free VRAM as reported by nvidia-smi; None means unknown."""
    try:
        result = subprocess.run(
            ['nvidia-smi', '--query-gpu=memory.free', '--format=csv,noheader,nounits'],
            capture_output=True, timeout=10, creationflags=NO_WINDOW, check=True)
        return int(result.stdout.splitlines()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def require_exclusive_gpu(minimum_free_mib=27_000):
    """Fail closed unless Ollama is empty and physical VRAM has model headroom."""
    if not _ollama_empty():
        return False
    free = gpu_free_mib()
    return free is not None and free >= minimum_free_mib


def comfy_gpu_free_mib():
    """Read primary device free VRAM from ComfyUI; None means unknown."""
    try:
        data = read_json(COMFY_URL, '/system_stats')
        devices = data.get('devices') if isinstance(data, dict) else None
        if not isinstance(devices, list) or not devices or not isinstance(devices[0], dict):
            return None
        value = devices[0].get('vram_free')
        return int(value) // (1024 * 1024) if isinstance(value, (int, float)) and value >= 0 else None
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        return None


def comfy_model_clear(timeout=60, minimum_free_mib=3_000):
    """Unload then stop ComfyUI; require process exit and physical VRAM release.

    ComfyUI's /free acknowledgement is asynchronous and its system_stats is
    allocator-specific, so it cannot alone prove that every model is unloaded.
    The managed process exit is the authoritative unload boundary. Only the
    scheduled task is stopped. Remaining workers block the handoff.
    """
    from comfy_interlock import end_remaining_workers, managed_workers
    if comfy_state() != 'idle' or _task_state() != 'Running' or not managed_workers():
        return False
    try:
        req = __import__('urllib.request', fromlist=['Request']).Request(
            COMFY_URL + '/free', data=b'{"unload_models":true,"free_memory":true}',
            headers={'Content-Type': 'application/json'}, method='POST')
        with open_api(req, timeout=5) as response:
            if response.status != 200:
                return False
    except (OSError, HTTPException, ValueError):
        return False
    workers = managed_workers()
    if not workers or comfy_state() != 'idle' or not _task_action('/End'):
        return False
    if not end_remaining_workers(workers):
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if comfy_state() == 'offline' and other_comfy_processes_present() is False:
            free = gpu_free_mib()
            return free is not None and free >= 27000
        time.sleep(1)
    return False


def _write_gpu_ticket():
    ticket = secrets.token_urlsafe(32)
    TICKET_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = TICKET_FILE.with_suffix('.ticket.tmp')
    temp.write_text(ticket, encoding='ascii')
    try:
        os.chmod(temp, 0o600)
    except OSError:
        pass
    os.replace(temp, TICKET_FILE)
    return ticket


def other_comfy_processes_present():
    """Fail closed if any ComfyUI worker exists before a fresh start.

    The current Python diagnostic can itself mention the ComfyUI path.
    """
    command = r'''$items = Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
  $_.ProcessId -ne __PID__ -and
  $_.Name -match '^(python|pythonw)\.exe$' -and
  $_.CommandLine -match '(?i)ComfyUI|main\.py'
}
@($items).Count'''.replace('__PID__', str(os.getpid()))
    try:
        result = subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',command],
                                capture_output=True,timeout=10,creationflags=NO_WINDOW,check=True)
        return int(result.stdout.decode('ascii',errors='replace').strip() or '0') > 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def start_comfy_exclusive(timeout=180, *, issue_ticket=True):
    """Verify Ollama absent, then start a ticket-gated exclusive ComfyUI."""
    from comfy_interlock import managed_listener, require_managed_guard
    from vram_scheduler import _ollama_port_free, _ollama_process_present, ollama_loaded_models
    require_managed_guard()
    if comfy_state() != 'offline' or other_comfy_processes_present() is not False:
        return False
    if not _ollama_port_free() or _ollama_process_present() is not False:
        return False
    if not require_exclusive_gpu():
        return False
    if comfy_state() != 'offline':
        return False
    try:
        if issue_ticket:
            _write_gpu_ticket()
        else:
            TICKET_FILE.unlink(missing_ok=True)
    except OSError:
        return False
    if not ensure_comfy_started(timeout=timeout):
        return False
    return (comfy_state() == 'idle' and managed_listener()
            and ollama_loaded_models() is None and not _ollama_port_free()
            and _ollama_process_present() is False)


def clear_comfy_models():
    """Require idle ComfyUI, unload all resident models, and verify headroom."""
    return comfy_model_clear()


def stop_comfy_if_idle(timeout=60):
    """Stop managed ComfyUI and verify process teardown released model VRAM."""
    from comfy_interlock import managed_listener
    state = comfy_state()
    workers = other_comfy_processes_present()
    if state == 'offline':
        free = gpu_free_mib()
        return workers is False and free is not None and free >= 27000
    if state != 'idle':
        return False
    # The console can retain an idle snapshot after ComfyUI has already exited.
    # Treat that state as safely stopped only when the listener, workers, and
    # scheduled task are all absent and physical VRAM is already free.
    if (workers is False and not managed_listener() and _task_state() != 'Running'):
        free = gpu_free_mib()
        if free is not None and free >= 27000:
            return True
    if not comfy_model_clear(timeout=timeout):
        return False
    return comfy_state() == 'offline'
