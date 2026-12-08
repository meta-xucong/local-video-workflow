"""Conservative single-GPU admission for cooperating local entry points."""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import subprocess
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
NO_WINDOW = 0x08000000 if os.name == 'nt' else 0


class GpuBusy(Exception):
    """Another operation holds the GPU, or the current owner is not safe to disturb."""


@contextmanager
def gpu_session():
    """Kernel lock released even on process exit. Never delete/replace its backing file."""
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open('a+b') as handle:
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise GpuBusy('GPU 由另一操作占用，未执行切换') from exc
            raise
        yield  # Closing the handle releases the lock.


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


def stop_comfy_if_idle(timeout=20):
    """Stop only the managed task, never kill an arbitrary listener by PID."""
    state = comfy_state()
    if state == 'offline':
        return True
    if state != 'idle' or _task_state() != 'Running':
        return False
    if comfy_state() != 'idle' or not _task_action('/End'):
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if comfy_state() == 'offline':
            return True
        time.sleep(1)
    return False
