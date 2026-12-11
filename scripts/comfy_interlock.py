"""Verify the installed Windows ComfyUI task and its GPU guard before switching."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from gpu_coordination import COMFY_URL, OLLAMA_URL, NO_WINDOW, GpuBusy

# Exact server.py after applying the documented guard on the supported revision.
GUARDED_SERVER_SHA256 = '6df0aa9b3368f2871238fe7566cbbdac9691cf0c65c5014238afe63524d4e73c'


def _query(command):
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
        capture_output=True, timeout=12, creationflags=NO_WINDOW, check=True,
    )
    return json.loads(result.stdout.decode('utf-8'))


def _managed_root():
    if COMFY_URL != 'http://127.0.0.1:8188' or OLLAMA_URL != 'http://127.0.0.1:11434':
        raise GpuBusy('GPU 互斥只支持本机的 8188 和 11434 端口')
    task = _query(r"""$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$t=Get-ScheduledTask -TaskPath '\' -TaskName 'ComfyUI_H3'
$user=[Security.Principal.WindowsIdentity]::GetCurrent()
$account=[Security.Principal.NTAccount]::new($t.Principal.UserId)
$sid=$account.Translate([Security.Principal.SecurityIdentifier]).Value
@{ action=@($t.Actions | ForEach-Object { @{exe=$_.Execute; args=$_.Arguments} }); sameUser=($sid -eq $user.User.Value); logon=$t.Principal.LogonType.ToString() } | ConvertTo-Json -Depth 4 -Compress
""")
    if not task['sameUser'] or task['logon'] != 'Interactive' or len(task['action']) != 1:
        raise GpuBusy('ComfyUI_H3 必须由当前用户通过单个交互式计划任务启动')
    action = task['action'][0]
    launcher = Path(action['exe'])
    if not launcher.is_absolute() or launcher.suffix.lower() != '.bat' or action['args']:
        raise GpuBusy('ComfyUI_H3 的启动器不符合受管配置')
    lines = launcher.read_text(encoding='utf-8-sig').splitlines()
    roots = [m[1] for line in lines if (m := re.fullmatch(r'cd /d "([^"]+)"', line.strip(), re.I))]
    starts = [line for line in lines if re.fullmatch(
        r'"\.venv\\Scripts\\python\.exe" main\.py --listen 127\.0\.0\.1 --port 8188(?: >> "[^"<>]+" 2>&1)?',
        line.strip(), re.I)]
    if len(roots) != 1 or len(starts) != 1:
        raise GpuBusy('ComfyUI_H3 启动器未指向预期的本地 Python 服务')
    root = Path(roots[0])
    if not root.is_absolute() or not (root / '.venv/Scripts/python.exe').is_file():
        raise GpuBusy('ComfyUI_H3 的 Python 路径无法确认')
    fingerprint = hashlib.sha256((root / 'server.py').read_bytes()).hexdigest()
    if fingerprint != GUARDED_SERVER_SHA256:
        raise GpuBusy('ComfyUI server.py 未通过 GPU 互斥版本校验')
    return root, launcher


def require_managed_guard():
    try:
        return _managed_root()
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        raise GpuBusy('无法验证受管 ComfyUI 启动器与 GPU 互斥服务') from exc


def managed_workers():
    """Identify the listener and its Python launcher before ending the task."""
    try:
        root, launcher = require_managed_guard()
        record = _query(r"""$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$listeners=@(Get-NetTCPConnection -LocalPort 8188 -State Listen)
if ($listeners.Count -ne 1 -or $listeners[0].LocalAddress -ne '127.0.0.1') { throw 'ambiguous listener' }
$items=@{}
Get-CimInstance Win32_Process | ForEach-Object { $items[[int]$_.ProcessId] = $_ }
$chain=@()
$id=[int]$listeners[0].OwningProcess
for($i=0; $i -lt 6 -and $items.ContainsKey($id); $i++) {
    $p=$items[$id]
    if ($i -gt 0 -and $p.CreationDate -gt $childCreated) { break }
    $started=(Get-Process -Id $id).StartTime.ToUniversalTime().Ticks
    if ([math]::Abs($started - $p.CreationDate.ToUniversalTime().Ticks) -gt 9) { break }
    $chain += @{pid=$id; exe=$p.ExecutablePath; cmd=$p.CommandLine; started=$started.ToString()}
    $childCreated=$p.CreationDate
    if ($p.ParentProcessId -eq 0 -or $p.ParentProcessId -eq $id) { break }
    $id=[int]$p.ParentProcessId
}
@{chain=$chain} | ConvertTo-Json -Depth 4 -Compress
""")
        chain = record['chain']
        if not chain or not chain[0]['exe'] or not chain[0]['cmd']:
            return False
        if not re.search(r'(?:^|[\\\s"])main\.py["\s].*--port\s+8188(?:\s|$)', chain[0]['cmd'], re.I):
            return False
        python = root / '.venv/Scripts/python.exe'
        config = (root / '.venv/pyvenv.cfg').read_text(encoding='utf-8').splitlines()
        homes = [line.partition('=')[2].strip() for line in config if line.partition('=')[0].strip() == 'home']
        expected = {python.resolve()}
        if len(homes) == 1 and Path(homes[0]).is_absolute():
            expected.add((Path(homes[0]) / 'python.exe').resolve())
        launcher_path = os.path.normcase(str(launcher.resolve()))
        workers = []
        for entry in chain:
            executable = Path(entry['exe']) if entry['exe'] else None
            if executable and executable.resolve() in expected:
                workers.append(entry)
            elif (workers and executable and executable.name.lower() == 'cmd.exe'
                  and launcher_path in os.path.normcase((entry['cmd'] or '').replace('/', '\\'))):
                return workers
            else:
                return False
        return False
    except (GpuBusy, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return False


def managed_listener():
    return bool(managed_workers())


def end_remaining_workers(workers):
    """Terminate only captured Python processes if the task left children behind."""
    for worker in workers:
        pid = int(worker['pid'])
        started = int(worker['started'])
        try:
            _query(f"""$ErrorActionPreference='Stop'
$p = Get-Process -Id {pid} -ErrorAction SilentlyContinue
if ($p) {{
    $null = $p.Handle
    if ($p.StartTime.ToUniversalTime().Ticks -eq {started}) {{
        $p.Kill()
        $null = $p.WaitForExit(5000)
    }}
}}
ConvertTo-Json -InputObject $true
""")
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
    return True
