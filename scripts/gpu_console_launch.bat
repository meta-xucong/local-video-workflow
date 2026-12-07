@echo off
rem GPU switch console launcher v2 (skill-bundled).
rem Primary path: scheduled task GPU_Console (pythonw, no window, detached from DSH Job Object, logon trigger, restarts 3x on failure).
rem Fallback: direct start python.exe when the task is missing.
rem If already running, just open the switch page.
rem Usage: gpu_console_launch.bat [browser]
rem   browser = also try to open http://127.0.0.1:8199 in the DSH right-side
rem   browser (via rundll32 url, which routes to the default browser handler;
rem   when the DSH link preference is In-App Sidebar it lands in the right panel).
rem   The system browser always opens as a fallback.
cd /d "%~dp0"
curl -fsS --max-time 5 http://127.0.0.1:8199/api/status >nul 2>&1
if %errorlevel% neq 0 (
    schtasks /Query /TN "GPU_Console" >nul 2>&1
    if not errorlevel 1 (
        schtasks /Run /TN "GPU_Console" >nul 2>&1
    ) else (
        start "GPU Console" /min "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe" gpu_switch_console.py
    )
)
for /L %%i in (1,1,20) do (
    curl -fsS --max-time 5 http://127.0.0.1:8199/api/status >nul 2>&1 && goto :ready
    ping -n 2 127.0.0.1 >nul
)
echo GPU switch console did not become ready at http://127.0.0.1:8199/
echo If task GPU_Console exists but the page stays down, run manually:
echo   schtasks /Run /TN "GPU_Console"
exit /b 1
:ready
if /i "%~1"=="browser" (
    start "" rundll32.exe url.dll,FileProtocolHandler http://127.0.0.1:8199
)
start "" http://127.0.0.1:8199