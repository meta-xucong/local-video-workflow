---
name: local-video-workflow
description: 通过本地 ComfyUI 生成 MiniMax H3 视频与 Qwen-Image 2.1 图片，支持文生视频、首尾帧、关键帧、参考图与混合双通道模式，含显存调度和 GPU 切换控制台。用户要求本地生成/重生成视频或图片、跑 H3 或 Qwen-Image 工作流、指定首尾帧或参考图时使用。
---

# 本地视频工作流 — MiniMax H3 + Qwen-Image

通过本地 ComfyUI 生成 MiniMax H3 视频。支持文生视频、首尾帧、关键帧、参考图模式。
同一套机制也覆盖 Qwen-Image 2.1 图片生成（共用同一 ComfyUI 实例）。

**2.0 核心升级**：
1. VRAM 显存调度器自动接管 Ollama ↔ ComfyUI 切换，不再需要用户手动操作 8199 控制台或 DSH 模型选择器。
2. 技能执行**第一步**就把 8199 控制台开在 DSH 右侧浏览器里——用户全程可看状态，意外时一键手动恢复。

---

## 显存互斥原理

RTX 5090 32GB 显存，两个模型不能同时驻留：

| 模型 | 显存占用 | 用途 |
|---|---|---|
| qwen4-uncensored (Ollama) | ~20–24 GB | DSH 思考 / 设计 prompt |
| MiniMax H3 全套 (ComfyUI) | ~25–30 GB | 视频生成 |
| Qwen-Image 2.1 全套 (ComfyUI) | ~20–23 GB | 图片生成 |

**调度器做的事**：ComfyUI 空闲 → 自动卸载 qwen4 → 提交工作流 → 等待完成 → 自动回召 qwen4。

---

## 架构

```
┌─────────────────────────────────────────────────────┐
│  DSH (调度者)                                       │
│  ⓪ 第一步: 打开 8199 控制台 (右侧浏览器, 状态可见)  │
│  ① 设计阶段: qwen4 在显存中, 讨论/定稿 prompt       │
│  ② 写 pending JSON + .cmd                          │
│  ③ 执行 .cmd → vram_scheduler.py run               │
│     └─ release (卸载 qwen4)                         │
│     └─ submit (提交工作流到 ComfyUI)                │
│     └─ wait (轮询队列直到空闲)                      │
│     └─ recall (回召 qwen4, keep_alive=30m)          │
│  ④ 分析结果, 继续对话                               │
└─────────────────────────────────────────────────────┘
        │ 意外/降级时
        ▼
┌─────────────────────────────────────────────────────┐
│  8199 GPU 控制台 (手动恢复备选)                     │
│  切到 Qwen4 / ComfyUI (H3) / Qwen-Image 2.1         │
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

- ComfyUI 运行在 8188（计划任务 `ComfyUI_H3`）
- Ollama 运行在 11434（用户手动拉起，无开机自启）
- 已加载 `env.ps1`：`. .\env.ps1`

### 完整流程

#### 阶段 ⓪ 打开控制台（技能执行的第一步，必做）

技能一开始执行，**第一件事**就是把 8199 控制台开在 DSH 右侧浏览器面板里，让用户全程看到当前状态（模式 / 显存 / 队列 / 切换日志），意外时一键手动恢复。

**Agent 操作**（按顺序尝试）：

1. **发聊天链接**（首选）：在回复中贴出
   `[GPU 切换控制台](http://127.0.0.1:8199)`
   当 DSH 链接偏好为 **In-App Sidebar** 时，用户点击即在右侧浏览器面板打开（右侧栏 Browser 标签页）。
2. **用户手动打开**（兜底）：右侧栏 Browser 标签 → 地址栏输入 `http://127.0.0.1:8199`；或按 `Ctrl+T` 新建 Browser 页。
3. **确认控制台进程活着**：`curl.exe -s --max-time 5 http://127.0.0.1:8199/api/status`。无响应 → 运行 `scripts\gpu_console_launch.bat`（经计划任务 `GPU_Console` 拉起，脱离 DSH Job Object）。

> 右侧浏览器面板没有 agent 工具（"Browser tabs register no tool"），只能靠聊天链接 / 用户操作 / 客户端插件打开。控制台页面本身 3 秒自动刷新，无需用户操作。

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

**调度器内部流程**：

1. **release** — `ollama stop qwen4-uncensored` → 轮询 `/api/ps` 确认卸载
2. **submit** — POST `/prompt` → 拿到 prompt_id
3. **wait** — 轮询 `/queue` 直到 `queue_running` + `queue_pending` 均为空
4. **recall** — `/api/generate` 触发加载 → 轮询 `/api/ps` 确认 qwen4 回到显存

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

- 内置 release（卸载 qwen4）→ 提交 → 轮询 → recall（回召 qwen4），`--no-scheduler` 跳过
- 默认模型 `qwen_image_2.1_int8_convrot.safetensors` + `qwen3vl_8b_int8_convrot` CLIP + `qwen_image_2.1_vae_bf16` VAE
- 输出在 `output/QwenImg_*.png`，路径由脚本打印
- 8199 控制台的「切到 Qwen-Image 2.1」按钮只负责把 GPU 让给 ComfyUI；图片提交由本脚本完成

---

## 8199 GPU 控制台（手动恢复备选）

调度器负责自动切换；控制台是**意外后的手动恢复**入口 + 状态可视化。技能第一步就打开它（见阶段 ⓪）。

### 切换目标

| 按钮 | POST 路由 | 物理动作 | 用途 |
|---|---|---|---|
| 切到 Qwen4 | `/api/switch/qwen` | 停 ComfyUI → 起 Ollama → 预热加载 qwen4 (keep_alive 2h) | 设计/对话 |
| 切到 ComfyUI (H3) | `/api/switch/comfyui` | 停 Ollama → 计划任务拉起 ComfyUI_H3 → 等 8188 就绪 | 视频生成 |
| 切到 Qwen-Image 2.1 | `/api/switch/qwenimage` | 同上（与 H3 共用同一 ComfyUI 实例，仅语义不同） | 图片生成 |

### API 路由

| 路由 | 说明 |
|---|---|
| `GET /` | 控制台页面（深色主题，3s 自动刷新） |
| `GET /api/status` | 模式 / 服务健康 / 显存 / 队列 / `comfyui_ready` / `gpu_free` |
| `GET /api/switch/log` | 切换日志（最近 20 条，含时间戳与错误级别） |
| `POST /api/switch/{qwen,comfyui,qwenimage}` | 同步切换（409 = 已有切换进行中） |

### 手动恢复流程（意外时）

1. 看右侧浏览器控制台状态：`mode`、`qwen_loaded`、`comfyui`、`gpu_used`、切换日志。
2. 该在 Qwen 却显示 ComfyUI → 点「切到 Qwen4」；该在 ComfyUI 却显示 Qwen → 点对应按钮。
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
| `recall` | 回召模型到显存 | 0 成功 / 1 失败 |
| `submit --workflow <path>` | 提交 API 格式工作流 | 0 成功 / 1 提交失败 / 2 服务不可达 |
| `wait --timeout <sec>` | 等待队列空闲 | 0 空闲 / 3 超时 |
| `run --workflow <path>` | release + submit + wait + recall | 综合 |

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
| Ollama 未运行 | release 跳过（无显存占用），recall 时自动 `ollama serve` |
| qwen4 未加载 | release 跳过，recall 正常加载 |
| ComfyUI 未运行 | submit 报错 exit 2；recall 不受影响 |
| wait 超时 | 打印警告，继续 recall（不阻塞） |
| recall 超时 | 120s 内未确认加载，打印警告但继续 |
| ComfyUI 崩溃 | h3_run.py exit 3（轮询失败 >5min），重启计划任务 |

---

## 与 1.0 的对比

| | 1.0 | 2.0 |
|---|---|---|
| 切换方式 | 用户手动操作 8199 控制台 | `vram_scheduler.py` 自动 |
| DSH 模型选择器 | 用户手动切 qwen-local ↔ AISelf | 不需要切（DSH 始终用 qwen4） |
| 用户交互 | 切完说"继续" | 执行 .cmd 即可 |
| 最终状态 | 用户手动切回 Qwen | 自动回召 qwen4 |
| 控制台角色 | 唯一切换入口 | 第一步开在右侧浏览器：状态可视化 + 手动恢复备选 |
| 控制台模式 | Qwen / ComfyUI 两种 | 新增 Qwen-Image 2.1 切换目标 + 切换日志 + 队列显示 |

---

## 部署

```powershell
# 1. 复制技能目录
Copy-Item -Recurse local-video-workflow "$env:USERPROFILE\.dsh\skills\local-video-workflow"

# 2. 加载环境变量
. "$env:USERPROFILE\.dsh\skills\local-video-workflow\env.ps1"

# 3. 验证
python "$env:USERPROFILE\.dsh\skills\local-video-workflow\scripts\vram_scheduler.py" status
```

---

## 注意事项

- **DSH 沙箱进程可见性**：DSH 回合内 `tasklist` 只列本回合进程树，查不到外部服务。用端口/HTTP 检查（`netstat -ano`、`/api/version`、`/api/status`）
- **gpu_console_launch.bat**：ASCII-only（CP936 代码页），用 `schtasks /Run /TN "GPU_Console"` 启动（脱离 DSH Job Object）；`gpu_console_launch.bat browser` 额外走 `rundll32 url.dll` 触发默认浏览器处理器（In-App Sidebar 偏好时落到右侧面板），系统浏览器兜底
- **控制台升级同步**：`GPU_Console` 任务指向安装目录的脚本；改完 v2 工作区脚本后要复制到 `C:\Users\Administrator\.dsh\skills\local-video-workflow\scripts\` 并 `schtasks /End` + `/Run` 重启
- **右侧浏览器无 agent 工具**：打开靠聊天链接（In-App Sidebar 偏好）或用户 Ctrl+T / 地址栏；agent 无法程序化打开标签页
- **两套 ComfyUI 安装**共享 `ComfyUI-Shared\models\`，同时运行会双重加载模型——建议只开一个实例
- **Ollama keep_alive**：`ollama stop` 卸载后服务仍在，下个请求自动重新加载。要真正让出显存必须 `ollama stop`（不是 `keep_alive:0`）