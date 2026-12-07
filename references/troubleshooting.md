# 本地视频工作流 环境参考与故障排查

## 本机环境拓扑

| 组件 | 值 |
|---|---|
| GPU | RTX 5090 / 32GB 显存（32607 MiB） |
| ComfyUI | v0.44.2，`D:\Comfy-Desktop\ComfyUI-Installs\ComfyUI (1)\ComfyUI\`，端口 8188 |
| 服务托管 | 计划任务 `ComfyUI_H3`（无触发器，仅手动 `schtasks /Run`），进程由 svchost 托管 |
| GPU 控制台 | 计划任务 `GPU_Console`（登录触发、失败重启 3 次、IgnoreNew），`pythonw.exe` 运行 `scripts/gpu_switch_console.py`，端口 8199，无窗口 |
| 启动脚本 | `C:\Users\Administrator\WorkBuddy\2026-12-05-00-04-25\comfyui_launch.bat` |
| 服务日志 | `C:\Users\Administrator\WorkBuddy\2026-12-05-00-04-25\comfyui_task.log` |
| 输出目录 | `D:\Comfy-Desktop\ComfyUI-Installs\ComfyUI (1)\ComfyUI\output\` |
| 视频在线预览 | `http://127.0.0.1:8188/view?filename=<文件名>&subfolder=&type=output` |

## H3 模型链路（全部在 ComfyUI-Shared/models/）

| 组件 | 文件 | 大小 |
|---|---|---|
| UNET (首尾帧/默认) | `minimax_h3_fl2va_pruned_int8_convrot.safetensors` | 19.5GB (int8) |
| UNET (参考图) | `minimax_h3_ref2va_pruned_int8_convrot.safetensors` | 19.5GB (int8) |
| 文本编码器 | `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` | 14.6GB (NVFP4/AWQ) |
| 视频 VAE | `minimax_h3_video_vae_int8_convrot.safetensors` | 2.6GB |
| 音频 VAE | `minimax_h3_audio_vae_fp32.safetensors` | 576MB |
| LoRA | `HMNSFW-Extreme-Realism.safetensors` | 593MB |

作者参数：Euler / 18 steps / shift 12 / simple scheduler。实测 768x432/56 帧生成 16-22 秒，显存峰值约 30.5GB。

**两个 UNET 的关系**：同架构同配方族（99.97% 权重相同，差异仅在后几层 `adaln_proj` 参考信号路由），每次运行只加载一个（UNETLoader `unet_name`）。ref2va 是"全集"——既吃 ReferenceToVideo 参考通道（`minimax_refs`），也吃 AddGuide 锚点通道（`minimax_keyframes`）；fl2va 只走锚点通道。**首尾帧 + 参考图混合模式 = ref2va 单模型 + ReferenceToVideo + AddGuide 链**（h3_run 的混合模式实现，e2e 已验证），不需要 hybrid 权重合并模型。h3_run 在 refs 模式未指定 `--model` 时自动切换到 ref2va。

## ⚠️ 显存互斥：H3 与本地 LLM 不能同时跑

- 本地 qwen4-uncensored（256K ctx）占用约 26.8GB；H3 峰值 30.5GB；两者叠加远超 32GB
- 跑 H3 前确认 Ollama 未运行：`curl http://127.0.0.1:11434/api/version`（或 `netstat -ano | findstr :11434`）；有则先 `taskkill /F /IM ollama.exe` 等。注意 DSH 沙箱内 `tasklist` 只列本回合进程树，查不到不代表没运行
- Ollama 的 keep_alive:0 卸载后服务仍在，下个请求会自动重新加载——要真正让出显存必须 taskkill
- Ollama 已设为纯手动模式（无任何开机自启），由用户手动拉起

## 常见故障

### 控制台页面打不开 / 8199 拒绝连接（2026-12-06 已确诊修复）

两个已修复的根因，留档防止回退：

1. **DSH Job Object 回收**：DSH 回合内用 `Start-Process`/`start` 拉起的 `gpu_switch_console.py` 属于该回合的 Job Object，回合结束即被连带杀死。表现为设计阶段刚打开页面、下一轮就"重新连接中"。修复：控制台改由计划任务 `GPU_Console` 承载（pythonw、InteractiveToken、脱离 DSH），`gpu_console_launch.bat` 优先 `schtasks /Run /TN "GPU_Console"`。恢复命令：`schtasks /Run /TN "GPU_Console"`。
2. **nvidia-smi 闪窗**：控制台每 3 秒轮询 nvidia-smi/netstat，`subprocess` 未带 no-window 标志时每次闪出终端。修复：`gpu_switch_console.py` 所有 subprocess 调用加 `creationflags=NO_WINDOW (0x08000000)`（常量已定义在文件头部）。

另注意：`gpu_switch_console.py` 的 `ThreadingHTTPServer` 必须保持 `allow_reuse_address = False`——Windows 上 SO_REUSEADDR 语义不同，开启后允许双重绑定，旧实例未死时新实例也能绑上同一端口，造成"两个控制台"假象。

### 控制台状态偶发"已停止"/ `/api/status` 慢（2026-12-06 已修复）

- 旧版 `get_status()` 在请求线程内同步探测 8188（urllib，timeout=3）。ComfyUI 停止时单次探测需约 2.06 秒，整个 `/api/status` 因此约 2.1 秒；生成期间 GPU 满载，探测超时会让页面把运行中的 ComfyUI 误报为"已停止"。
- 修复：后台线程每 3 秒探测一次，HTTP 请求只读缓存；ComfyUI HTTP 超时但 8188 仍在监听时判定为运行中；缓存超过 15 秒未更新时标记 `stale`。修复后 `/api/status` 实测 7–15 毫秒返回。
- 以下为原始排查记录，仍然有效：
- 本机已确认的客户端差异：对**关闭端口**，curl 连接约 7-23 ms 即拒绝，而 Python `socket.connect`/urllib/`Invoke-RestMethod` 约 2.02-2.08 秒才拒绝（WinError 10061）。对**开放端口**，所有客户端连接都快，慢的是服务端 `get_status()` 本身。机制未完全定位（Defender 实时防护/WFP 嫌疑，加排除路径无效），不影响使用。
- 后果：`gpu_console_launch.bat` 若用 `--max-time 1`/`2` 探测 `/api/status` 会必然超时（curl exit 28），控制台明明健康却误报"未就绪"、exit 1。已修复：探测超时改 `--max-time 5`，等待改 `ping -n 2 127.0.0.1 >nul`。
- 验证服务用 curl 或 `netstat -ano`，不要用 Python urllib 做快速探测；DSH 沙箱内 `tasklist` 看不到外部进程，一律以端口/HTTP 为准。

### 页面"重新连接中"
后端挂了或 WebSocket 断。先 `curl http://127.0.0.1:8188/system_stats` 确认：
- 不通 → `schtasks /Run /TN "ComfyUI_H3"` 重启，等 30-60 秒
- 通但页面连不上 → 刷新页面即可（WebSocket 握手 101 才算正常）

### HTTP 400 提交失败
常见原因按历史出现顺序：
1. payload 缺 `class_type` → 用本 skill 的转换函数，勿手拼 payload
2. `SaveVideo: Required input is missing: video` → 节点连接未转换成 `[node_id, slot]` 引用
3. `LoraLoader: Required input is missing: model/clip` → 工作流 JSON 中 LoRA 节点 inputs.link 为 None（需回填 link id）。assets 里的是已修复版本
4. 图片模式提交失败 → 检查：首尾帧需 H3 节点的 `first_frame`/`last_frame` 为 `[LoadImage_id, 0]` 引用；关键帧需 `MiniMaxH3AddGuide` 的 `positive` 链正确接入 `BasicGuider`；参考图需 `MiniMaxH3ReferenceToVideo` 替换了 H3 节点且下游连线已重定向。`h3_run.py` 的 `apply_images()` 在提交前打印注入的节点信息，报错时先看 stdout

### 图片上传失败（/upload/image）

- `h3_run.py` 用 multipart 上传到 ComfyUI input 目录，文件名前缀 `h3skill_`。上传失败（HTTP 错误）会在提交前报出，不进入生成阶段。
- 上传的图片累积在 `ComfyUI/input/` 目录，文件名含随机后缀不会互相覆盖。定期清理 `h3skill_*` 即可。
- 图片路径校验在 `qwen_pipeline.py`（设计文件阶段）和 `h3_run.py`（提交前）各做一次，两处都要求绝对路径、png/jpg/jpeg/webp 扩展名。

### 无日志进程死亡（崩溃）
RTX 5090 (Blackwell) + ComfyUI 0.44.2 的已知不稳定模式：进程直接消失、无任何错误日志、显存清空。
- Z-Image Turbo 链路（`z_image_turbo_bf16` + `qwen_3_4b`）在 VAE 加载阶段 100% 崩溃——**勿在页面加载其他模型的工作流模板**
- H3 链路验证稳定（连续成功多次），但生成完空闲期偶发崩溃；视频文件落盘不受影响
- 崩溃后直接重启计划任务即可

### LoRA 是否生效的判定
看服务日志中 `Model MiniMaxH3 prepared ... N patches attached`：
- `210 patches attached` = LoRA 已生效
- `0 patches attached` = LoRA 未加载

## 历史记录：旧版 Ollama 调用陷阱（不适用于当前 runner）

以下排查记录来自 2026-12-05 的旧版自动设计流水线。当前 `scripts/qwen_pipeline.py` 已改为仅执行用户确认的 JSON 定稿，不再启动 Ollama、调用 Qwen、停止服务或自动启动 ComfyUI。不要按本节旧流程重建或扩展当前 runner。

实测结论（2026-12-05 排查），写死在 `qwen_pipeline.py` 里，勿"优化"回去：

1. **后台 python 里等 CLI 会无限挂起**：`subprocess.run([ollama,'run',model,prompt])` 在后台任务/管道环境下，CLI 收尾阶段不退出（服务端 43s 就完成生成并返回 200，客户端挂死）。前台直跑 7-60s 正常
2. **无 prompt 参数 = 交互 REPL**：`ollama run model` 不带 prompt 参数时进入交互模式，Windows 管道 stdin 下挂起不加载模型
3. **正确架构 = 分离 serve + HTTP API**：`Popen([ollama,'serve'], creationflags=DETACHED|NEW_PROCESS_GROUP, stdio=DEVNULL)` 起服务 → `/api/generate`（stream:false, keep_alive:'10m'）调用。实测全程 74s 出片
4. **stdin 必须 DEVNULL**：继承被阻塞的父 stdin 会导致 CLI 挂起
5. **设计前必须 taskkill 全部 ollama 进程**：托盘 `ollama app.exe` 会自动重生 serve 服务，坏状态下 API 500 或挂起
6. `ollama run` CLI 拉起的服务本身是健康的（日志在 `%LOCALAPPDATA%\Ollama\server.log`），早期 API 500 的根因是托盘重生服务的状态问题

## 已废弃：旧版本地模型分工模式

- **本地 qwen（WorkBuddy 会话）**：创意设计、prompt 编写、分镜规划、结果分析——不受内容限制
- **ComfyUI H3**：纯本地推理引擎，对 prompt 语义无任何过滤（已实测确认，NSFW prompt 直接通过）
- 本节描述的旧会话直调与 `present_files` 流程已废弃。当前顺序和人工切换关卡以 Skill 根目录的 `SKILL.md` 为准。
