# 本地视频工作流 — 部署与 GPU 运维说明

本 README 是本机技能安装和 GPU 工作台维护手册。创意生产入口与规则见 [SKILL.md](SKILL.md)；所有图片、视频和姿势迁移生产均属于 OpenMontage 项目，通过 `cinematic-local` pipeline 和持久化 job 运行。这里保留的 runner、工作流和控制台资料用于后端集成、部署、运维与排故，不构成独立创作流程。

## 本机环境要求

| 组件 | 版本/路径 |
|---|---|
| GPU | RTX 5090 / 32GB (32607 MiB) |
| ComfyUI | v0.44.2, `D:\Comfy-Desktop\ComfyUI-Installs\ComfyUI (1)\ComfyUI\` |
| Ollama | `C:\Users\Administrator\AppData\Local\Programs\Ollama\` |
| 模型 | qwen4-uncensored:latest (35GB) |
| Python | 3.13.x (ComfyUI .venv 或系统 Python) |
| 计划任务 | `ComfyUI_H3` (ComfyUI), `GPU_Console` (8199 控制台) |

全部模型文件在 `D:\Comfy-Desktop\ComfyUI-Shared\models\`：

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

显存互斥需要 Windows 上的受管 ComfyUI。支持的 ComfyUI 源码提交为 `e6515b16ed360b01bd6548bffaca193f88f181fb`。先备份 `server.py`，从 ComfyUI 根目录执行 `git apply --check <补丁完整路径>` 和 `git apply <补丁完整路径>`。运行时会检查实际启动目录中的 `server.py` 指纹。补丁为 `/prompt` 及其 `/api/prompt` 别名启用一次性提交票据，并在服务进程内独占绑定 `127.0.0.1:11434`。[GPU 互斥补丁](references/comfyui-server-gpu-interlock.patch)

根目录下的 `ComfyUI_H3` 计划任务使用当前用户的交互式登录，配置绝对路径的批处理启动器，不得自动重启。启动器在 ComfyUI 根目录运行 `".venv\Scripts\python.exe" main.py --listen 127.0.0.1 --port 8188`。Ollama 在同一用户下以 `ollama serve` 运行，关闭托盘自启。服务启动和模型切换通过已配置控制台或调度器进行。

在 Git checkout 根目录运行以下部署命令。它按原部署设计同步运行时文件；如果安装目录已有本地定制，请先比较后再手工部署，避免覆盖定制内容。此次文档更新仅同步 `SKILL.md` 与 `README.md`，没有同步运行时代码或扩展。

```powershell
$src = (Get-Location).Path
$dst = "$env:USERPROFILE\.dsh\skills\local-video-workflow"
New-Item -ItemType Directory -Force -Path $dst | Out-Null
foreach ($entry in 'SKILL.md', 'README.md', 'assets', 'references', 'scripts') {
    Copy-Item -Path (Join-Path $src $entry) -Destination $dst -Recurse -Force
}
if (-not (Test-Path "$dst\env.ps1")) {
    Copy-Item -Path "$src\env.ps1" -Destination $dst
}
. "$dst\env.ps1"
python "$dst\scripts\vram_scheduler.py" status
```

### 安装 QPose 自动开页和 ComfyUI Queue 扩展

1. 在 DSH 的 **Plugins → Add plugin** 中选择本地目录，指定 checkout 内 `integrations/dsh-qpose-autopen` 的绝对路径并启用。保留该 checkout，DSH 从此目录加载插件。
2. 将 checkout 内的 `integrations/comfyui/dsh_manual_gpu` 整个目录复制到受管 ComfyUI 根目录下的 `custom_nodes`，使扩展位于 `custom_nodes/dsh_manual_gpu`。更新时同步扩展。队列空闲时通过受管流程重启 ComfyUI，再刷新 ComfyUI 页面。

QPose 自动开页只需要 DSH 插件与 QPose 本地服务。ComfyUI Queue/Run 扩展和互斥补丁属于受管 GPU 运维及后端能力。媒体生产仍由 OpenMontage 项目 job 提交。

### 安装 DSH 的 Qwen4 请求恢复插件

在 DSH 的 **Plugins → Add plugin** 中添加并启用 checkout 内的 `integrations/dsh-local-video-gpu-recovery`。插件适用于 `qwen-local` 的连接错误和超时。它通过 GPU 控制台确认受管交接正在进行，最多等待 30 分钟。控制台确认交接成功、ComfyUI 离线、GPU 锁已释放，且 Ollama 确认目标模型已加载到显存后，插件在仍打开的同一步重试一次模型请求。默认目标是 `qwen4-uncensored:latest`。如果调度器使用 `OLLAMA_MODEL` 覆盖了默认模型，请在 DSH 进程环境中使用相同的设置。

对于支持 `wait_timed_out` 的 OpenMontage 部署，`submit --wait` 或 `wait` 以退出码 `2` 返回时，保留输出中的 job ID，用 `om wait <project> <job-id> --timeout <seconds>` 继续查询原任务。生成任务状态以原 job 为准。DSH 插件仅重试模型请求，任务提交与恢复由 OpenMontage 管理。

### 本地工作台

启动技能工作台时先检查健康状态并复用已就绪实例。Backlot 和 QPose 是单独部署的服务，按本机目录和解释器配置。

| 工作台 | 健康检查 | 本机参考路径与启动方式 |
|---|---|---|
| GPU 控制台 | `http://127.0.0.1:8199/api/status` | `schtasks /Run /TN "GPU_Console"` |
| OpenMontage Backlot | `http://127.0.0.1:4750/api/health` | 在 `C:\Users\Administrator\Documents\deepseek-harness\default-workspace\OpenMontage` 运行 `.\.venv\Scripts\python.exe -m backlot serve --port 4750` |
| QPose 姿势参考台 | `http://127.0.0.1:8787/reference_library/web/` 和同目录 `app.js` | 在 `D:\AI\qwen21-nsfw-pose-skill` 运行 `& 'C:\Program Files\Python312\python.exe' -u .\qpose.py serve --bind 127.0.0.1 --port 8787` |

显式调用技能后，已启用的 QPose 扩展等待服务可访问并在 DSH 右侧 **Browser** 打开姿势页。超时时可在服务就绪后点「重试」或粘贴链接。控制台与 Backlot 可从技能进度链接打开。[QPose 姿势参考台](http://127.0.0.1:8787/reference_library/web/#pose)

## GPU 调度器的运维验证

以下命令只读取工作台和调度器状态。日常媒体生产由 OpenMontage 持久任务调用受管后端。

```powershell
# 只读状态快照
python scripts\vram_scheduler.py status

# 运维验证 ComfyUI / Ollama 健康（请确认当前环境状态）
curl http://127.0.0.1:8188/system_stats
curl http://127.0.0.1:11434/api/version
```

`release` 与 `recall` 会改变模型驻留或服务状态，仅在明确的运维/恢复场景中使用，并先确认 GPU 锁和队列状态：

```powershell
python scripts\vram_scheduler.py release
python scripts\vram_scheduler.py recall
```

不要运行独立媒体 runner 或直接向 ComfyUI 提交生产任务。OpenMontage 负责媒体 job、项目归属、审批和可恢复状态。

## 保留的运行文件

技能包中保留以下运行时文件，供已部署 OpenMontage 后端、受管调度器、控制台和运维排故使用，不是 DSH 创意生成入口：

| 文件 | 说明 |
|---|---|
| `scripts\vram_scheduler.py` | 显存调度器；生产后端复用已安装版本 |
| `scripts\qwen_img_run.py` | Qwen-Image 调度执行器；只由受管后端管理 |
| `scripts\h3_run.py` | H3 工作流转换、提交、轮询和 GPU 事务；只由受管后端管理 |
| `scripts\qwen_pipeline.py` | 设计文件校验与 H3 协调兼容代码；不作为推荐创作入口 |
| `scripts\gpu_switch_console.py` | 8199 手动状态、预热与恢复控制台 |
| `scripts\gpu_console_launch.bat` | 控制台启动器（ASCII-only，CP936） |
| `scripts\qwen_design.json` | 兼容设计模板，供后端/维护核对字段 |
| `assets\H3_with_lora_workflow.json` | H3 UI 格式工作流 |
| `assets\QwenImage_workflow.json` | Qwen-Image API 格式工作流 |
| `references\troubleshooting.md` | 运维故障排查 |

## 8199 控制台与 GPU 状态

控制台由 `GPU_Console` 计划任务承载，可从 DSH 右侧 Browser 查看。[GPU 切换控制台](http://127.0.0.1:8199/)

调度器、控制台手动切换和已安装 Queue 扩展共享系统级跨进程锁。队列忙、状态未知或锁占用时拒绝切换，不终止任务。该互斥覆盖按约定在同一用户下运行的受管服务和本地工具。

| 按钮 | API | 作用 |
|---|---|---|
| 切到 MiniMax H3 | `POST /api/switch/comfyui` | 释放 Ollama 后启动受管 ComfyUI 并预热 H3 |
| 切到 Qwen-Image 2.1 | `POST /api/switch/qwenimage` | 释放 Ollama 后启动受管 ComfyUI 并预热 Qwen-Image |
| 切到 Qwen4 | `POST /api/switch/qwen` | 停止受管 ComfyUI，启动 Ollama 并预热 Qwen4 |

模型预热仅用于受管任务维护/恢复；不要随后在 ComfyUI 页面手动 Queue 创意生产工作流。媒体生成应通过 OpenMontage job。受管 ComfyUI 地址为 [http://127.0.0.1:8188/](http://127.0.0.1:8188/)。

| 路由 | 说明 |
|---|---|
| `GET /` | 控制台页面（3 秒自动刷新） |
| `GET /api/status` | 只读状态：模式、服务健康、显存、队列、GPU 锁、事务记录和切换禁用原因。顶层 `stale` 指探测快照；`handoff.stale` / `handoff.age_seconds` 指事务记录；活动状态以 GPU 锁为准。 |
| `GET /api/switch/log` | 最近 20 条切换日志，含时间戳和错误级别 |
| `POST /api/switch/comfyui` | 切到 MiniMax H3；锁占用、队列忙或队列未知时拒绝 |
| `POST /api/switch/qwenimage` | 切到 Qwen-Image 2.1；同上 |
| `POST /api/switch/qwen` | 切到 Qwen4；同上 |

### 运维恢复

1. 查看控制台 `mode`、`qwen_loaded`、`comfyui`、`gpu_used`、队列与切换日志。
2. 事务显示提交结果未知时，先运行 `python scripts\vram_scheduler.py reconcile` 并核对结果；不要重复提交 OpenMontage job。
3. 入队前 HTTP 400 的 `prompt_outputs_failed_validation` 是明确拒绝，不会产生 history。受管 runner 仅在完整、限长响应符合该结构时登记终止，再按既有互斥检查恢复；超时、5xx、异常结构或超限响应仍保持未知，禁止重放提交。旧版本留下的未知记录不能因 history 为空直接清除；需要单独核验并安全停止受管空闲 ComfyUI，确认进程退出后重新对账，执行结果仍记为未知。
4. 控制台切换期间按钮禁用并显示进度；确认状态后再恢复工作。
4. 控制台不可用时运行 `scripts\gpu_console_launch.bat` 或 `schtasks /Run /TN "GPU_Console"`。
5. 日志存在 `error` 行时参见 `references\troubleshooting.md`。

`GPU_Console` 计划任务指向安装目录的 `scripts\gpu_switch_console.py`。升级运行时实现后，须在没有活动任务时依部署步骤同步相关调度与控制台脚本，再重启任务；仅更新本文档不需要重启。

```powershell
schtasks /End /TN "GPU_Console"
schtasks /Run /TN "GPU_Console"
```

## 调度器运维参考

| 子命令 | 运维作用 | 退出状态 |
|---|---|---|
| `status` | 打印 GPU/Ollama/ComfyUI 状态快照 | 0 |
| `release` | 卸载 Ollama 模型；需先确认运维场景 | 0 成功 / 1 失败 |
| `recall` | 安全停止受管 ComfyUI 后回召；需先确认运维场景 | 0 确认成功 / 非零未确认 |
| `submit --workflow <path>` | 独立提交已停用；不可用于创作 | 1 |
| `wait --timeout <sec>` | 等待队列空闲；通常由受管事务使用 | 0 空闲 / 3 超时 |
| `run --workflow <path>` | 完整 GPU 事务接口；项目生产由 OpenMontage 后端持久 job 管理 | 0 成功 / 非零异常 |
| `reconcile` | 对账未知事务结果 | 以命令报告为准 |

环境变量：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `OLLAMA_URL` | `http://127.0.0.1:11434` | Ollama API 地址 |
| `OLLAMA_MODEL` | `qwen4-uncensored:latest` | 要调度的模型 |
| `COMFYUI_URL` | `http://127.0.0.1:8188` | ComfyUI API 地址 |
| `VRAM_RECALL_KEEP` | `30m` | recall 后 keep_alive |
| `VRAM_WAIT_TIMEOUT` | `3600` | wait 超时秒数 |
| `VRAM_POLL_INTERVAL` | `3` | 轮询间隔秒数 |

## 故障边界

| 场景 | 行为 |
|---|---|
| Ollama 已确认离线 | 可跳过卸载；受管回召可启动本机 Ollama |
| ComfyUI 已确认离线 | 受管实例可自动启动；不能因 HTTP 超时直接判断服务离线 |
| 队列忙碌/未知或 GPU 锁被占用 | 拒绝切换，不终止任务 |
| 生成超时、提交或终态不明 | 保留项目状态、job、日志和 ComfyUI 现场；通过原 job 恢复查询，不重复提交 |
| 回召超时/未确认 | 返回非零或未确认状态；不要声称已恢复，不要继续向 Qwen4 发起推理 |

### Ollama 卸载后又被续租 / release 超时

`do_release()` 在总计 180 秒的预算内等待目标模型清空。首次发送 `keep_alive: 0` 后，若有效 `/api/ps` 仍显示唯一目标模型，可在上次成功确认后至少间隔 5 秒再次请求卸载。卸载轮询期间受管 Ollama 监听进程可能因受管重启而更换 PID：每轮重新读取监听身份，能重新验证（唯一、同用户、受管）则接受新 PID 继续轮询；身份未知（无法读取）或停止前身份反复变化才立即失败，不盲目重放、不以强杀驻留模型作为兜底。模型清空后仍须确认 Ollama 服务/worker 退出、端口释放和至少 27000 MiB 物理显存空余，才允许启动 ComfyUI。

失败日志包含 `elapsed`、`unload_attempts`、`last_loaded` 和 `snapshot_current`；后者为 false 时，最近驻留列表只是旧证据，不代表当前状态。进行中的推理或上下文压缩收尾可能重新续租；GPU 锁不覆盖所有直接 Ollama 客户端，也不提供请求排空保证。运行媒体任务前暂停其他使用本机 Qwen4 的会话；本修复不能保证在持续并发推理时完成切换。不要把 `expires_at` 已过期当作已经卸载，也不要直接篡改项目 job 以重提。

回召（`do_recall`）与停止侧采用同一身份契约：加载/续租前重新验证监听进程，能重新验证则接受新 PID 续租；身份未知（无法读取）才拒绝加载或确认结果。worker 默认 `VRAM_RECALL_KEEP=30m`，控制台与 `_recover` 使用 `2h`；30 分钟窗口内无后续任务时模型可能自行卸载，属正常 TTL，不代表回召失败。

离线测试命令为 `python -m unittest discover -s tests -v`。

## 注意事项

- DSH 沙箱中的 `tasklist` 可能只列出本回合进程树；检查外部服务应使用端口/HTTP（如 `netstat -ano`、`/api/version`、`/api/status`）。
- `gpu_console_launch.bat` 使用 ASCII 文本和 CP936 代码页；`schtasks /Run /TN "GPU_Console"` 可脱离 DSH Job Object 启动控制台。
- 控制台实现升级时同步配套调度/协调脚本；不要只替换正在运行的控制台脚本。
- DSH 右侧 Browser 支持聊天链接（In-App Sidebar 偏好）与地址栏导航；QPose 扩展负责显式调用技能后的姿势页导航。
- 两套 ComfyUI 安装共享 `ComfyUI-Shared\models\`；同时运行会双重加载模型，建议只启动一个实例。
- `ollama stop` 仅卸载模型，服务仍在且下个请求可重新加载。受管调度器先通过 `/api/ps` 确认清空，再停止已验证身份的 Ollama 服务并验证进程/端口/显存，不能只卸载而保留服务后就启动 ComfyUI。
- OpenMontage 本机创作、姿势参考、任务恢复和本地合成的权威说明见 `OpenMontage/AGENTS.md`、`OpenMontage/AGENT_GUIDE.md`、`OpenMontage/local_gpu_runtime/README.md` 与 `pipeline_defs/cinematic-local.yaml`。
