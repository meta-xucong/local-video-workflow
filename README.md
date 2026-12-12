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
# 1. 在 Git checkout 根目录运行，复制技能运行文件到 DSH skills
$src = (Get-Location).Path
$dst = "$env:USERPROFILE\.dsh\skills\local-video-workflow"
New-Item -ItemType Directory -Force -Path $dst | Out-Null
foreach ($entry in 'SKILL.md', 'README.md', 'assets', 'references', 'scripts') {
    Copy-Item -Path (Join-Path $src $entry) -Destination $dst -Recurse -Force
}
if (-not (Test-Path "$dst\env.ps1")) {
    Copy-Item -Path "$src\env.ps1" -Destination $dst
}

# 2. 加载环境变量
. "$dst\env.ps1"

# 3. 验证调度器
python "$dst\scripts\vram_scheduler.py" status
```

### 安装 QPose 自动开页和 ComfyUI Queue 扩展

1. 在 DSH 的 **Plugins → Add plugin** 中选择本地目录，指定 checkout 内 `integrations/dsh-qpose-autopen` 的绝对路径并启用。保留该 checkout，DSH 从此目录加载插件。
2. 将 checkout 内的 `integrations/comfyui/dsh_manual_gpu` 整个目录复制到受管 ComfyUI 根目录下的 `custom_nodes`，使扩展位于 `custom_nodes/dsh_manual_gpu`。更新时同步该扩展。队列空闲时通过受管流程重启 ComfyUI，再刷新 ComfyUI 页面。

QPose 自动开页仅需 DSH 插件和 QPose 本地服务。ComfyUI 的手动 Queue/Run 需要互斥补丁、Queue 扩展和更新后的调度与控制台脚本。

### 安装 DSH 的 Qwen4 请求恢复插件

在 DSH 的 **Plugins → Add plugin** 中添加并启用 checkout 内的 `integrations/dsh-local-video-gpu-recovery`。插件适用于 `qwen-local` 的连接错误和超时。它通过 GPU 控制台确认受管交接正在进行，最多等待 30 分钟。控制台确认交接成功、ComfyUI 离线、GPU 锁已释放，且 Ollama 确认目标模型已加载到显存后，插件在仍打开的同一步重试一次模型请求。默认目标是 `qwen4-uncensored:latest`。如果调度器使用 `OLLAMA_MODEL` 覆盖了默认模型，请在 DSH 进程环境中使用相同的设置。

对已支持 `wait_timed_out` 的本地 OpenMontage 部署，`submit --wait` 或 `wait` 以退出码 `2` 返回时，保留输出中的 job ID，用 `om wait <project> <job-id> --timeout <seconds>` 继续查询原任务。生成任务状态以原 job 为准。DSH 插件仅重试模型请求，任务提交由 OpenMontage 管理。

### 本地工作台

技能启动时先检查已配置的工作台并复用就绪实例。Backlot 和 QPose 来自单独部署，按本机实际位置配置其工作目录和 Python 解释器。

| 工作台 | 健康检查 | 本机参考路径与启动方式 |
|---|---|---|
| GPU 控制台 | `http://127.0.0.1:8199/api/status` | `schtasks /Run /TN "GPU_Console"` |
| OpenMontage Backlot | `http://127.0.0.1:4750/api/health` | 在 `C:\Users\Administrator\Documents\deepseek-harness\default-workspace\OpenMontage` 运行 `.\.venv\Scripts\python.exe -m backlot serve --port 4750` |
| QPose 姿势参考台 | `http://127.0.0.1:8787/reference_library/web/` 和同目录 `app.js` | 在 `D:\AI\qwen21-nsfw-pose-skill` 运行 `& 'C:\Program Files\Python312\python.exe' -u .\qpose.py serve --bind 127.0.0.1 --port 8787` |

显式调用 `local-video-workflow` 后，已启用的插件等待 QPose 服务可访问，并在当前会话的 DSH 右侧 **Browser** 打开姿势页。等候超时时可在服务就绪后点击「重试」，或把姿势页链接粘贴到 Browser 地址栏。控制台与 Backlot 可通过技能进度里的链接打开。[QPose 姿势参考台](http://127.0.0.1:8787/reference_library/web/#pose)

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

## 8199 控制台与手动 Queue

技能启动时检查控制台，可从 DSH 右侧 Browser 查看。链接偏好设为 **In-App Sidebar** 时，点击链接即在右侧打开。[GPU 切换控制台](http://127.0.0.1:8199/)

自动生成、手动切换与 Queue 扩展共享系统级跨进程锁。队列忙、状态未知或锁占用时拒绝操作。此互斥覆盖同一用户下按约定运行的受管服务和本地工具。

| 按钮 | API | 作用 |
|---|---|---|
| 切到 MiniMax H3 | `POST /api/switch/comfyui` | 释放 Ollama 后启动受管 ComfyUI 并预热 H3 |
| 切到 Qwen-Image 2.1 | `POST /api/switch/qwenimage` | 释放 Ollama 后启动受管 ComfyUI 并预热 Qwen-Image 2.1 |
| 切到 Qwen4 | `POST /api/switch/qwen` | 停止受管 ComfyUI，启动 Ollama 并预热 Qwen4 |

H3 和 Qwen-Image 2.1 的切换仅完成模型预热。等控制台显示预热成功后，通过 `http://127.0.0.1:8188/` 打开当前受管 ComfyUI，手动打开对应工作流并点原有 **Queue/Run**。安装 Queue 扩展后，原按钮通过调度器提交，要求预热记录属于当前受管实例。手动生成结束后，可在控制台切回 Qwen4。[受管 ComfyUI](http://127.0.0.1:8188/)

`GET /api/status` 返回状态，`GET /api/switch/log` 返回切换日志。页面分别显示探测快照和 GPU 事务记录的新鲜度，活动状态以实时 GPU 锁为准。自动生成提交前失败且具备安全条件时会回召 Qwen4。若 POST 已尝试但终态未知，先运行 `python scripts\vram_scheduler.py reconcile`，核对成功后再切换。

> `GPU_Console` 计划任务指向**安装目录**的脚本。升级后必须同步：
> ```powershell
> # 无运行中任务时，按部署步骤同步所有调度与控制台脚本，再重启
> schtasks /End /TN "GPU_Console"; schtasks /Run /TN "GPU_Console"
> ```

## 控制台恢复

如需恢复控制台页面，可运行以下任一命令。

```powershell
# 启动控制台
schtasks /Run /TN "GPU_Console"

# 或直接用 .bat
scripts\gpu_console_launch.bat
```

严格互斥模式下，使用正常 runner 或已安装扩展的 ComfyUI Queue/Run 提交任务。长链 runner 必须同步等待其 `--hold-gpu` 子进程，不应在一个父租约内并行启动子 runner。