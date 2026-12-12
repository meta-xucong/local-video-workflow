---
name: local-video-workflow
description: 通过本地 ComfyUI 生成 MiniMax H3 视频与 Qwen-Image 2.1 图片，支持文生视频、首尾帧、关键帧、参考图与混合双通道模式。启动 GPU 控制台、OpenMontage Backlot 和 QPose 姿势参考台。用户要求本地生成或重生成视频或图片、逐镜头制作、指定首尾帧或参考图、续跑 OpenMontage 项目时使用。
---

# 本地视频工作流 — MiniMax H3 + Qwen-Image

通过本地 ComfyUI 生成 MiniMax H3 视频。支持文生视频、首尾帧、关键帧、参考图模式。
同一套机制也覆盖 Qwen-Image 2.1 图片生成（共用同一 ComfyUI 实例）。

**2.0 核心升级**

1. 显存调度器自动切换 Ollama 和 ComfyUI，完成生成并回召 Qwen4。
2. 技能执行的第一步是检查三个本地工作台。GPU 控制台显示调度状态，也支持手动预热模型后在 ComfyUI 中排队。

---

## 显存互斥原理

RTX 5090 32GB 显存，两个模型不能同时驻留：

| 模型 | 显存占用 | 用途 |
|---|---|---|
| qwen4-uncensored (Ollama) | ~20–24 GB | DSH 思考 / 设计 prompt |
| MiniMax H3 全套 (ComfyUI) | ~25–30 GB | 视频生成 |
| Qwen-Image 2.1 全套 (ComfyUI) | ~20–23 GB | 图片生成 |

**调度器做的事**：拿到跨进程 GPU 锁 → 确认 ComfyUI 空闲或离线 → 验证 Ollama 卸载 → 启动/确认 ComfyUI → 提交并等待本次任务终态 → 确认队列空闲、停止受管 ComfyUI → 验证 Qwen4 回召。

8199 状态轮询只读。自动生成、控制台显式切换和装有扩展的 ComfyUI Queue/Run 共用同一把 GPU 锁。忙、未知或无法验证时拒绝操作。生成期间避免直接启动服务、绕过扩展提交工作流或向 Ollama 发送新推理。

---

## 架构

```
┌─────────────────────────────────────────────────────┐
│  DSH (调度者)                                       │
│  ⓪ 第一步: 检查 GPU 控制台、Backlot 和 QPose         │
│  ① 设计阶段: qwen4 在显存中, 讨论/定稿 prompt       │
│  ② 写 pending JSON + .cmd                          │
│  ③ 执行 .cmd → vram_scheduler.py run               │
│     └─ release (卸载 qwen4)                         │
│     └─ submit (提交工作流到 ComfyUI)                │
│     └─ wait (确认本次 prompt ID 终态)              │
│     └─ recall (回召 qwen4, keep_alive=30m)          │
│  ④ 分析结果, 继续对话                               │
└─────────────────────────────────────────────────────┘
        │ 意外/降级时
        ▼
┌─────────────────────────────────────────────────────┐
│  8199 GPU 控制台 (手动预热与恢复)                   │
│  切到 Qwen4 / MiniMax H3 / Qwen-Image 2.1           │
│  状态: 模式/服务/显存/队列/切换日志                 │
└─────────────────────────────────────────────────────┘
```

自动调度负责切换 GPU 模式。启用视频的图片阶段时，用户需要在 H3 开始前确认首帧。控制台可用于查看状态和手动恢复。

---

## 文件结构

```
local-video-workflow/
├── SKILL.md                          ← 本文件
├── README.md                         ← 部署说明
├── env.ps1                           ← 环境变量
├── .gitignore
├── assets/
│   ├── H3_with_lora_workflow.json    ← H3 视频工作流 (UI 格式)
│   └── QwenImage_workflow.json       ← Qwen-Image 2.1 图片工作流 (API 格式)
├── references/
│   └── troubleshooting.md            ← 故障排查
└── scripts/
    ├── vram_scheduler.py             ← 2.0 核心: 显存调度器
    ├── h3_run.py                     ← H3 工作流转换 + 提交 + 轮询 + 输出
    ├── qwen_img_run.py               ← Qwen-Image 图片生成 (提交 + 轮询 + 输出)
    ├── qwen_pipeline.py              ← 设计文件校验 + 调用 h3_run
    ├── gpu_switch_console.py         ← 8199 手动控制台 (备用/降级)
    ├── gpu_console_launch.bat        ← 控制台启动器
    └── qwen_design.json              ← 设计模板 (全字段)
```

---

## 快速使用

### 前置条件

- 使用 8188 上的受管 ComfyUI（计划任务 `ComfyUI_H3`）和 11434 上的 Ollama，按 [部署说明](README.md#安装) 应用互斥补丁并关闭 Ollama 托盘自启。
- 在技能目录加载环境变量 `. .\env.ps1`。手动 Queue 和 QPose 自动开页需要各自的扩展，安装步骤见 [部署说明](README.md#安装)。

### 完整流程

#### 阶段 ⓪ 启动工作台（技能执行的第一步）

设计或切换模型前，用 5 秒超时检查以下本地服务。复用已就绪的实例。连接被拒时，启动已配置的服务后复查。保留受管后台任务的 job ID。机器路径以 [部署说明](README.md#本地工作台) 中的本机安装为准。

- **GPU 控制台**检查 `http://127.0.0.1:8199/api/status`。连接被拒时运行 `schtasks /Run /TN "GPU_Console"`。
- **OpenMontage Backlot** 检查 `http://127.0.0.1:4750/api/health`。如果 OpenMontage 已部署且连接被拒，以其目录为工作目录启动受管后台任务 `.\.venv\Scripts\python.exe -m backlot serve --port 4750`。
- **QPose 姿势参考台**检查 `http://127.0.0.1:8787/reference_library/web/` 返回 HTTP 200 且同目录 `app.js` 可读取。如果 QPose 已部署且连接被拒，以其目录为工作目录启动受管后台任务 `python -u .\qpose.py serve --bind 127.0.0.1 --port 8787`，使用 QPose 配置的 Python 解释器。此命令仅启动本地参考网页。

在启动进度中提供 [GPU 切换控制台](http://127.0.0.1:8199/)、[OpenMontage Backlot](http://127.0.0.1:4750/) 和 [QPose 姿势参考台](http://127.0.0.1:8787/reference_library/web/#pose) 链接，方便用户在 DSH 右侧 Browser 打开。DSH 链接偏好设为 **In-App Sidebar** 时可直接点击，也可在 Browser 地址栏粘贴。安装并启用 QPose 扩展后，显式调用本技能会触发扩展等待服务可访问并打开姿势页。扩展超时后可在服务就绪时点击「重试」或使用链接。报告任何未就绪的服务，并通过调度器确认 GPU 生成是否可继续。

继续已有 OpenMontage 项目时，优先打开用户指定的项目、剧本、分镜或素材。也可从现有计划或 Backlot 的项目列表定位。保留项目的当前状态。没有明确目标项目时，再确认项目目标、时长或平台。

#### 阶段 ① 设计（qwen4 在显存中）

DSH 模型选择器 = `qwen-local/qwen4-uncensored`。与用户讨论视频设计，定稿后写入 pending 文件：

```
minimax-h3-pending-<task-id>.json
```

JSON schema：

```json
{
  "prompt": "视频描述...",
  "negative": "",
  "seed": -1,
  "steps": 18,
  "length": 120,
  "width": 1920,
  "height": 1072,
  "lora_strength": 1.0,
  "prefix": "H3_run",
  "model": "minimax_h3_fl2va_pruned_int8_convrot.safetensors",
  "first_frame": "D:\\path\\to\\first.png",
  "last_frame": null,
  "keyframes": [{"path": "D:\\path\\to\\kf.png", "frame_idx": 24}],
  "refs": ["D:\\path\\to\\ref1.png"]
}
```

- `length` = 秒数 × 24（24fps 固定），会被 qwen_pipeline 吸附到 17k+5 网格（如 124 → 124）
- `model` 默认 fl2va；**用 refs 时必填 ref2va**（`minimax_h3_ref2va_pruned_int8_convrot.safetensors`），
  因为 ReferenceToVideo 通道需要 ref2va 权重（混合模型路线未启用）。
  直接调 h3_run 时未指定 `--model` 也会自动切换到 ref2va；qwen_pipeline 路径则需设计文件显式写明
- refs + anchors ≤ 9 个槽位（每个锚点图也占一个 ref 槽位）
- `first_frame`/`last_frame`/`keyframes` 走 AddGuide 锚点通道；`refs` 走 ReferenceToVideo 参考通道，两类可混用
  （ref2va 单模型即可同时承载两个通道，无需 hybrid 合并模型）
- 所有图片路径为绝对路径
- `qwen_design.json` 是完整字段模板，复制后填值即可

#### 阶段 ② 生成（调度器自动切换）

执行对应的 `.cmd` 文件，或直接调用：

```powershell
# 方式 A: 通过 qwen_pipeline.py (推荐, 有设计文件校验)
python scripts\qwen_pipeline.py --design-file minimax-h3-pending-<task-id>.json

# 方式 B: 直接调用 vram_scheduler.py (已知 API 格式工作流 JSON)
python scripts\vram_scheduler.py run --workflow <api格式.json>
# 注意: vram_scheduler submit 只接受 API 格式; assets 里的 H3 工作流是 UI 格式,
# 日常生成走方式 A (qwen_pipeline → h3_run 内部完成 UI→API 转换 + 参数覆盖)
```

在同一 GPU 锁内执行上述切换。未确认提交结果、生成仍在进行、队列未知或无法确认受管服务已停止时，不自动回召；先检查 8199 与 ComfyUI，再显式恢复。不要用分开的 release、提交、recall 命令代替一次完整生成事务。

#### 视频需要先生成图片时

在视频设计 JSON 中加入 `"image_stage": {"prompt": "首帧画面描述", "width": 1344, "height": 768}`，并将 `first_frame` 留空。`image_stage` 接受单独生图脚本的设计参数。省略该字段或设为 `null` 时直接走视频流程。

1. 首次运行 `qwen_pipeline.py --design-file <设计文件>`。脚本只生成一张图片，确认 Qwen4 已回召后输出图片路径并退出。
2. 在聊天中给用户展示这张图（优先内嵌预览，必要时附本地路径或 ComfyUI 预览链接），并等待用户明确确认这张图可作首帧。脚本退出码 0 在此处表示图片阶段完成。收到确认前停在当前对话阶段。
3. 用户确认后，对**同一份**设计运行 `qwen_pipeline.py --design-file <设计文件> --confirm-image`。脚本核验设计和图片内容，再以该图为 H3 首帧。等待期间重复运行第一条命令会重新显示已有图片。要重生成可修改图片描述或用新的设计文件名。

设计旁的 `*.image-stage.json` 保存续跑所需的图片路径和校验摘要。图片或设计内容变更后需重新预览并确认。此分支要求自动调度。

#### 阶段 ③ 分析结果

qwen4 已自动回召。DSH 直接读取输出视频路径，分析、讨论、迭代。

#### Qwen-Image 2.1 图片生成（可选分支）

同一 ComfyUI 实例、同一调度机制，产物是图片：

```powershell
# 设计文件 (prompt/negative/width/height/steps/cfg/seed/prefix)
python scripts\qwen_img_run.py --design-file design.json
# 或直接 CLI
python scripts\qwen_img_run.py --prompt "描述" --width 1344 --height 768 --steps 28 --cfg 3.0
```

- H3 和 Qwen-Image 采用同一严格调度事务；不支持 `--no-scheduler`。提交前故障在条件可验证时回召 Qwen4；提交结果未知时保留 ComfyUI 现场。
- 默认模型 `qwen_image_2.1_int8_convrot.safetensors` + `qwen3vl_8b_int8_convrot` CLIP + `qwen_image_2.1_vae_bf16` VAE
- 输出在 `output/QwenImg_*.png`，路径由脚本打印

---

## 8199 GPU 控制台（手动切换和恢复）

通过控制台查看 GPU、服务和队列状态，手动预热 H3 或 Qwen-Image，或切回 Qwen4。常规自动生成仍用调度器。

### 切换目标

| 按钮 | POST 路由 | 物理动作 | 用途 |
|---|---|---|---|
| 切到 Qwen4 | `/api/switch/qwen` | 停止受管 ComfyUI，启动 Ollama 并预热 Qwen4 | 设计与对话 |
| 切到 MiniMax H3 | `/api/switch/comfyui` | 确认 Ollama 卸载并退出后启动受管 ComfyUI，预热 H3 | 手动视频生成 |
| 切到 Qwen-Image 2.1 | `/api/switch/qwenimage` | 确认 Ollama 卸载并退出后启动受管 ComfyUI，预热 Qwen-Image 2.1 | 手动图片生成 |

控制台仅完成模型预热。预热成功后，在当前受管 ComfyUI 实例手动打开对应工作流，再用原有 **Queue/Run** 按钮提交。扩展在 GPU 锁保护下提交任务。[受管 ComfyUI](http://127.0.0.1:8188/)

### API 路由

| 路由 | 说明 |
|---|---|
| `GET /` | 控制台页面（深色主题，3s 自动刷新） |
| `GET /api/status` | 只读状态：模式、服务健康、显存、队列、GPU 锁、事务记录及切换禁用原因 `switch_block_reason`。顶层 `stale` 指探测快照；`handoff.stale` / `handoff.age_seconds` 指事务记录，是否正在执行仍以 GPU 锁为准。 |
| `GET /api/switch/log` | 切换日志（最近 20 条，含时间戳与错误级别） |
| `POST /api/switch/comfyui` | 切换到 MiniMax H3（409 = 锁被占用或队列繁忙；队列未知时拒绝） |
| `POST /api/switch/qwenimage` | 切换到 Qwen-Image 2.1（同上） |
| `POST /api/switch/qwen` | 切换到 Qwen4（同上） |

### 手动恢复流程（意外时）

1. 看右侧浏览器控制台状态：`mode`、`qwen_loaded`、`comfyui`、`gpu_used`、切换日志。
2. 事务显示提交结果未知时，先运行 `python scripts\vram_scheduler.py reconcile`，核对成功后再切换。需要恢复设计时点「切到 Qwen4」。
3. 切换期间按钮禁用、显示进度；完成后状态行恢复。
4. 控制台本身挂了 → `scripts\gpu_console_launch.bat`（或 `schtasks /Run /TN "GPU_Console"`）。
5. 切换日志里有 `error` 行 → 对照 `references\troubleshooting.md`。

> 控制台由计划任务 `GPU_Console` 承载（pythonw 无窗口、登录触发、失败重启 3×1min），指向安装目录
> `C:\Users\Administrator\.dsh\skills\local-video-workflow\scripts\gpu_switch_console.py`。
> **升级控制台后必须同步到安装目录并重启任务**，否则跑的还是旧版。

---

## vram_scheduler.py 子命令

| 子命令 | 作用 | 退出码 |
|---|---|---|
| `status` | 打印 GPU/Ollama/ComfyUI 状态快照 | 0 |
| `release` | 卸载 Ollama 模型 | 0 成功 / 1 失败 |
| `recall` | 安全停止受管 ComfyUI 后回召 | 0 确认成功 / 非零未确认 |
| `submit --workflow <path>` | 独立提交已停用，改用 `run` | 1 |
| `wait --timeout <sec>` | 等待队列空闲 | 0 空闲 / 3 超时 |
| `run --workflow <path>` | 在同一锁内切换、生成和回召 | 0 成功 / 非零异常 |

### 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `OLLAMA_URL` | `http://127.0.0.1:11434` | Ollama API 地址 |
| `OLLAMA_MODEL` | `qwen4-uncensored:latest` | 要调度的模型 |
| `COMFYUI_URL` | `http://127.0.0.1:8188` | ComfyUI API 地址 |
| `VRAM_RECALL_KEEP` | `30m` | recall 后 keep_alive |
| `VRAM_WAIT_TIMEOUT` | `3600` | wait 超时秒数 |
| `VRAM_POLL_INTERVAL` | `3` | 轮询间隔秒数 |

---

## 边界情况处理

| 场景 | 行为 |
|---|---|
| Ollama 已确认离线 | 可跳过卸载；回召可启动本机 Ollama |
| ComfyUI 已确认离线 | 受管实例可自动启动；不因 HTTP 超时判离线 |
| 队列忙碌/未知或 GPU 锁被占用 | 拒绝切换，不终止任务 |
| 生成超时、提交或终态不明 | 保留现场，不自动回召 |
| 回召超时 | 非零退出，不声称回召成功 |

---

## 与 1.0 的对比

| | 1.0 | 2.0 |
|---|---|---|
| 切换方式 | 用户手动操作 8199 控制台 | `vram_scheduler.py` 自动 |
| DSH 模型选择器 | 用户手动切 qwen-local ↔ AISelf | 不需要切（DSH 始终用 qwen4） |
| 用户交互 | 切完说"继续" | 执行 .cmd 即可 |
| 最终状态 | 用户手动切回 Qwen | 自动回召 qwen4 |
| 控制台角色 | 唯一切换入口 | 查看状态、手动预热模型和恢复 |
| 控制台模式 | Qwen / ComfyUI 两种 | Qwen4、MiniMax H3、Qwen-Image 2.1，加上切换日志与队列状态 |

---

## 部署

按 [安装步骤](README.md#安装) 部署技能运行文件和受管 ComfyUI，再安装 QPose 与 Queue 扩展。完成后运行 `python scripts\vram_scheduler.py status` 检查调度器状态。

---

## 注意事项

- **DSH 沙箱进程可见性**：DSH 回合内 `tasklist` 只列本回合进程树，查不到外部服务。用端口/HTTP 检查（`netstat -ano`、`/api/version`、`/api/status`）
- **gpu_console_launch.bat**：ASCII-only（CP936 代码页）；用 `schtasks /Run /TN "GPU_Console"` 脱离 DSH Job Object 启动控制台
- **控制台升级同步**：同时部署全部协调/调度脚本，确认无任务后重启 `GPU_Console`；不要单独替换控制台脚本。
- **DSH 右侧 Browser** 支持聊天链接（In-App Sidebar 偏好）和地址栏导航。QPose 扩展负责显式调用技能后的姿势页导航。
- **两套 ComfyUI 安装**共享 `ComfyUI-Shared\models\`，同时运行会双重加载模型——建议只开一个实例
- **Ollama keep_alive**：`ollama stop` 卸载后服务仍在，下个请求自动重新加载。本技能发送卸载请求后通过 `/api/ps` 验证，无需关闭服务