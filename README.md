# 本地视频工作流 — 部署说明 (MiniMax H3 + Qwen-Image)

## 环境要求

| 组件 | 版本/路径 |
|---|---|
| GPU | RTX 5090 / 32GB (32607 MiB) |
| ComfyUI | v0.44.2, `D:\Comfy-Desktop\ComfyUI-Installs\ComfyUI (1)\ComfyUI\` |
| Ollama | `C:\Users\Administrator\AppData\Local\Programs\Ollama\` |
| 模型 | qwen4-uncensored:latest (35GB) |
| Python | 3.13.x (ComfyUI .venv 或系统 Python) |
| 计划任务 | `ComfyUI_H3` (ComfyUI), `GPU_Console` (8199 控制台) |

## 模型文件

全部在 `D:\Comfy-Desktop\ComfyUI-Shared\models\`：

| 组件 | 文件 | 大小 |
|---|---|---|
| UNET (H3 首尾帧) | `diffusion_models\minimax_h3_fl2va_pruned_int8_convrot.safetensors` | 19.5GB |
| UNET (H3 参考图) | `diffusion_models\minimax_h3_ref2va_pruned_int8_convrot.safetensors` | 19.5GB |
| UNET (Qwen-Image) | `diffusion_models\qwen_image_2.1_int8_convrot.safetensors` | 6.8GB |
| 文本编码器 (H3) | `text_encoders\qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` | 14.6GB |
| 文本编码器 (Qwen-Image) | `text_encoders\qwen3vl_8b_int8_convrot.safetensors` | 8.7GB |
| 视频 VAE | `vae\minimax_h3_video_vae_int8_convrot.safetensors` | 2.6GB |
| 音频 VAE | `vae\minimax_h3_audio_vae_fp32.safetensors` | 0.6GB |
| 图片 VAE (Qwen-Image) | `vae\qwen_image_2.1_vae_bf16.safetensors` | 0.6GB |
| LoRA | `loras\HMNSFW-Extreme-Realism.safetensors` | 0.6GB |
| Turbo LoRA | `loras\minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors` | 1.8GB |

## 安装

显存互斥需要 Windows 上的受管 ComfyUI。支持的 ComfyUI 源码提交为 `e6515b16ed360b01bd6548bffaca193f88f181fb`。先备份 `server.py`，从 ComfyUI 根目录执行 `git apply --check <补丁完整路径>` 和 `git apply <补丁完整路径>`。运行时会检查实际启动目录中的 `server.py` 指纹。补丁为 `/prompt` 及其 `/api/prompt` 别名启用一次性提交票据，并在服务进程内独占绑定 `127.0.0.1:11434`。 [GPU 互斥补丁](references/comfyui-server-gpu-interlock.patch)

根目录下的 `ComfyUI_H3` 计划任务使用当前用户的交互式登录，配置一个绝对路径的批处理启动器，任务不得自动重启。启动器在 ComfyUI 根目录运行 `".venv\Scripts\python.exe" main.py --listen 127.0.0.1 --port 8188`。Ollama 在同一用户下以 `ollama serve` 运行，关闭托盘自启。启动和切换均通过控制台或调度脚本执行。

```powershell
# 1. 复制技能目录到 DSH skills
$src = "C:\Users\Administrator\Documents\deepseek-harness\default-workspace\local-video-workflow"
$dst = "$env:USERPROFILE\.dsh\skills\local-video-workflow"
Copy-Item -Recurse -Force $src $dst

# 2. 加载环境变量
. "$dst\env.ps1"

# 3. 验证调度器
python "$dst\scripts\vram_scheduler.py" status
```

## 验证清单

```powershell
# ComfyUI 健康
curl http://127.0.0.1:8188/system_stats

# Ollama 健康
curl http://127.0.0.1:11434/api/version

# 调度器状态
python scripts\vram_scheduler.py status

# 手动测试 release
python scripts\vram_scheduler.py release

# 手动测试 recall
python scripts\vram_scheduler.py recall
```

## 日常使用

```powershell
# 加载环境
. .\env.ps1

# 设计阶段: DSH 与用户讨论, 写 pending JSON

# 生成阶段: 一条命令
python scripts\qwen_pipeline.py --design-file ..\minimax-h3-pending-xxx.json

# 或直接调用 H3：内置完整的 GPU 事务
python scripts\h3_run.py --prompt "..." --prefix H3_run

# Qwen-Image 2.1 图片生成 (同一调度机制):
python scripts\qwen_img_run.py --prompt "描述" --width 1344 --height 768
python scripts\qwen_img_run.py --design-file design.json   # CLI 参数优先
```

### 先生成首帧再生成视频

在视频设计 JSON 中设置 `"image_stage": {"prompt": "首帧画面描述", "width": 1344, "height": 768}`，让 `first_frame` 保持 `null`。省略 `image_stage` 或设为 `null` 时按普通视频流程执行。

```powershell
# 生成首帧，回召 Qwen4，并输出图片路径
python scripts\qwen_pipeline.py --design-file .\video-design.json

# 展示图片并收到用户明确确认之后，使用这张图作为 H3 首帧
python scripts\qwen_pipeline.py --design-file .\video-design.json --confirm-image
```

等待确认时，重复执行第一条命令会显示当前待确认的图片。确认记录保存在设计文件旁。设计或图片内容有变更时，需再次运行第一条命令并确认新结果。提交结果不明、超时或队列状态未知时不自动回召。如果成功生成但未确认 Qwen4 回召，脚本返回 5，并打印恢复提示。

离线测试命令为 `python -m unittest discover -s tests -v`。

## 2.0 新增文件

| 文件 | 说明 |
|---|---|
| `scripts\vram_scheduler.py` | 显存调度器（独立 submit 已停用，使用 run） |
| `scripts\qwen_img_run.py` | Qwen-Image 2.1 图片生成 (提交 + 轮询 + 输出, 支持 --design-file) |
| `env.ps1` | 环境变量集中管理 |
| `SKILL.md` | 技能文档 (2.0 流程) |
| `assets\QwenImage_workflow.json` | Qwen-Image 2.1 图片工作流 (API 格式) |
| `scripts\qwen_design.json` | 设计文件全字段模板 |

## 保留的 1.0 文件

| 文件 | 说明 |
|---|---|
| `scripts\h3_run.py` | 工作流转换、提交、轮询和 GPU 事务 |
| `scripts\qwen_pipeline.py` | 设计文件校验 (2.0 增加调度器集成) |
| `scripts\gpu_switch_console.py` | 8199 手动控制台 (**2.0 升级**: 新增 Qwen-Image 2.1 切换目标、切换日志、队列/就绪状态显示) |
| `scripts\gpu_console_launch.bat` | 控制台启动器 (**2.0 升级**: `browser` 参数走 rundll32 触发右侧浏览器) |
| `assets\H3_with_lora_workflow.json` | H3 工作流 (不变) |
| `references\troubleshooting.md` | 故障排查 (不变) |

## 8199 控制台（2.0 升级）

技能执行**第一步**就把它开在 DSH 右侧浏览器（聊天链接 `[GPU 切换控制台](http://127.0.0.1:8199)`，In-App Sidebar 偏好下点击即开；兜底 Ctrl+T）。

自动生成与手动切换共享系统级跨进程锁。队列忙、状态未知或锁占用时不会抢占任务。此互斥面向同一用户下按约定运行的本地工具，不隔离不同用户或手工启动的其他 GPU 程序。

两个按钮：**切到 Qwen4** / **仅启动 ComfyUI 服务**。后者会确认 Ollama 模型卸载、服务退出，再启动独占 ComfyUI；不会签发工作流提交 ticket，也不会加载 H3 或 Qwen-Image。实际生成应由调度脚本发起。

页面分别显示探测快照和 GPU 事务记录的新鲜度；活动状态以实时 GPU 锁为准。提交前失败且具备安全条件时，自动回召 Qwen4。若 POST 已尝试但终态未知，不能以队列为空作为证据；先运行 `python scripts\vram_scheduler.py reconcile`，核对成功后再切换。

API：`GET /api/status`、`GET /api/switch/log`、`POST /api/switch/qwen`、`POST /api/switch/comfyui`。`POST /api/switch/qwenimage` 只是服务预启动的旧版兼容路由，不代表加载图片模型。

> `GPU_Console` 计划任务指向**安装目录**的脚本。升级后必须同步：
> ```powershell
> # 无运行中任务时，按部署步骤同步所有调度与控制台脚本，再重启
> schtasks /End /TN "GPU_Console"; schtasks /Run /TN "GPU_Console"
> ```

## 降级方案

如果调度器出问题，8199 控制台仍然可用（右侧浏览器里直接点按钮）：

```powershell
# 启动控制台
schtasks /Run /TN "GPU_Console"

# 或直接用 .bat
scripts\gpu_console_launch.bat
```

严格互斥模式不支持 `--no-scheduler` 或绕过调度器的独立 `submit`。控制台仅支持受保护的服务切换；生成使用正常 runner。长链 runner 必须同步等待其 `--hold-gpu` 子进程，不应在一个父租约内并行启动子 runner。