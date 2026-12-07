# 本地视频工作流 — 环境变量
# 用法: . .\env.ps1  (点号 + 空格 + 路径)
# 或:   . D:\AI\local-video-workflow\env.ps1

# ── ComfyUI ──────────────────────────────────────────
$env:COMFYUI_URL  = 'http://127.0.0.1:8188'
$env:COMFYUI_DIR  = 'D:\Comfy-Desktop\ComfyUI-Installs\ComfyUI (1)\ComfyUI'
$env:COMFYUI_INPUT = "$env:COMFYUI_DIR\input"
$env:COMFYUI_OUTPUT = "$env:COMFYUI_DIR\output"

# ── Ollama ───────────────────────────────────────────
$env:OLLAMA_URL   = 'http://127.0.0.1:11434'
$env:OLLAMA_MODEL = 'qwen4-uncensored:latest'

# ── VRAM 调度器 ──────────────────────────────────────
$env:VRAM_RECALL_KEEP   = '30m'       # recall 后 keep_alive 时长
$env:VRAM_WAIT_TIMEOUT  = '3600'      # wait 超时 (秒)
$env:VRAM_POLL_INTERVAL = '3'         # 轮询间隔 (秒)

# ── 模型目录 (ComfyUI-Shared) ────────────────────────
$env:COMFY_SHARED = 'D:\Comfy-Desktop\ComfyUI-Shared\models'

# ── 技能目录 ─────────────────────────────────────────
$env:H3_SKILL_DIR = Split-Path -Parent $MyInvocation.MyCommand.Path

# ── 计划任务名 ───────────────────────────────────────
$env:COMFY_TASK = 'ComfyUI_H3'
$env:CONSOLE_TASK = 'GPU_Console'

# ── GPU 切换控制台 (8199, 手动恢复备选) ──────────────
$env:GPU_CONSOLE_URL = 'http://127.0.0.1:8199'

Write-Host '✅ 本地视频工作流 环境变量已加载' -ForegroundColor Green
Write-Host "   COMFYUI_URL  = $env:COMFYUI_URL"
Write-Host "   OLLAMA_URL   = $env:OLLAMA_URL"
Write-Host "   OLLAMA_MODEL = $env:OLLAMA_MODEL"
Write-Host "   VRAM_RECALL_KEEP = $env:VRAM_RECALL_KEEP"
Write-Host "   H3_SKILL_DIR = $env:H3_SKILL_DIR"
Write-Host "   GPU_CONSOLE_URL = $env:GPU_CONSOLE_URL"