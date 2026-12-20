---
name: local-video-workflow
description: 启动和检查本地创作工作台（GPU 切换控制台、OpenMontage Backlot、QPose 姿势参考台），并为 OpenMontage 的本地 GPU 工作流提供运维入口。用户要求本地生成或重生成视频或图片、逐镜头制作、指定首尾帧或参考图、或续跑 OpenMontage 项目时使用。
---

# 本地视频工作流 — 工作台与 GPU 调度入口

本技能负责工作台入口与本地 GPU 环境切换。所有创意媒体生产，包括 MiniMax H3 视频、Qwen-Image 2.1 图片、独立图片生成、姿势迁移、首帧/参考图制作和逐镜头重做，都必须在 OpenMontage 项目中通过 `cinematic-local` pipeline 与持久化 GPU job 完成。

**生产权责**

- OpenMontage 独占创意生产流程：项目、pipeline 阶段、检查点、镜头、素材版本、审批、清单与最终合成。
- OpenMontage 的 `local_qwen_image`（含 `pose_transfer` 模式）与 `local_minimax_h3` 通过项目生产后端持久化 job。后端复用本技能已安装的调度器。不要在 OpenMontage 之外直接调用生成 runner、脚本或 ComfyUI。
- 本技能只在用户需要本地媒体生产或相关工作台时作为入口：检查工作台、提供链接、协助确认 GPU 状态，然后转入 OpenMontage 的项目/pipeline 流程。技能本身不负责创意生产编排。
- 不要创建 pending JSON、以独立脚本生成首帧、直接运行 H3/Qwen-Image runner、直接向 ComfyUI 提交工作流，或以脚本输出代替项目 job。部署、故障恢复及下方操作文档中明确的运维命令仍供诊断和维护使用，不是生产路径。

## 本地 GPU 互斥

RTX 5090 32GB 上 Qwen4 与 ComfyUI 生成模型不能同时驻留。已有 `vram_scheduler`、GPU 控制台与 Queue 扩展共同保护跨进程 GPU 锁；OpenMontage 后端通过已安装调度器提交，并把 job ID、任务状态和输出绑定到项目。

队列忙、锁占用、状态未知、提交结果不明或任务未到终态时，保留项目检查点、job 与日志。不要抢占、重复提交、直接启动另一份 ComfyUI、绕过调度器或向 Ollama 发起新推理。轮询超时不代表生成失败或已取消：保留原 job ID，按 OpenMontage 文档恢复查询同一 job。

## 执行流程

### ⓪ 检查工作台

在创意处理或 GPU 切换前，用 5 秒超时检查本地服务，复用已就绪实例。连接被拒时，仅启动已部署且已配置的工作台，然后复查。保留受管后台任务的 job ID。机器路径和启动方式见 [部署说明](README.md#本地工作台)。

- GPU 控制台：检查 `http://127.0.0.1:8199/api/status`。连接被拒时运行 `schtasks /Run /TN "GPU_Console"`。
- OpenMontage Backlot：检查 `http://127.0.0.1:4750/api/health`。若已部署而不可用，以 OpenMontage 目录为工作目录，按 [README](README.md#本地工作台) 中的命令启动受管后台任务。
- QPose 姿势参考台：检查 `http://127.0.0.1:8787/reference_library/web/` 返回 HTTP 200，且同目录 `app.js` 可读取。若已部署而不可用，按 README 使用 QPose 配置的 Python 解释器启动参考网页服务。

在进度中提供 [GPU 切换控制台](http://127.0.0.1:8199/)、[OpenMontage Backlot](http://127.0.0.1:4750/) 和 [QPose 姿势参考台](http://127.0.0.1:8787/reference_library/web/#pose) 链接。安装并启用 QPose 扩展后，显式调用本技能会触发姿势页导航；超时后服务就绪时可重试或使用链接。说明哪些服务未就绪，并依据调度器状态判断 GPU 工作能否继续。

### ① 生产与续跑

所有创意媒体任务转至 OpenMontage 项目。遵循 `OpenMontage/AGENT_GUIDE.md` 的 Rule Zero 和 `OpenMontage/AGENTS.md` 本机约定：使用 `cinematic-local`、读取 pipeline manifest 和相应 stage director、完成 preflight 与审批，在项目目录中以 OpenMontage 工具提交持久 job。

继续已有工作时，优先打开用户指定的项目、剧本、分镜或素材，检查 Backlot 与项目状态，保留当前阶段和检查点。没有目标项目时，在 OpenMontage 中确定项目目标后再初始化；不得绕过项目系统临时生成媒体。

逐镜头视频、Qwen-Image 2.1 独立生图、首帧制作和 QPose 姿势迁移都属于 OpenMontage 的 `assets` 阶段。即使只交付单张图，也要先确定项目及已获批准的 `scene_plan` 镜头，再提交图片 job。把选定的 QPose 姿势参考图作为本地素材纳入项目。角色图和生成首帧的审批、摘要绑定与 job 关联按 OpenMontage `local_gpu_runtime/README.md` 办理。将生成图片用作 H3 首帧前，先请用户确认具体版本，再绑定对应的已批准图片 job。

OpenMontage `submit --wait` 或 `wait` 返回 `wait_timed_out: true` / 退出码 2 时，记录原 job ID 和状态，使用 `om wait <project> <job-id> --timeout <seconds>` 查询同一任务。未知状态时先检查 job、worker 日志和 GPU 控制台，禁止盲目重提。回召未确认时先处理同一事务的 GPU 状态，不继续发起 Qwen4 推理。

### ② GPU 控制台用途

8199 控制台用于只读状态检查、必要时手动预热模型与恢复；预热不是媒体生产任务的提交方式。媒体生成始终由 OpenMontage 项目 job 调度。控制台 API、恢复流程、子命令、环境变量、故障边界和部署细节见下方 [README](README.md)。

## 操作文档与目录

[README.md](README.md) 保留 GPU 锁、ComfyUI/Ollama、工作台部署、控制台、扩展安装、排故、恢复和维护脚本的运维资料。脚本和工作流文件继续保留供受管后端和运维使用；它们不是本技能推荐的创作入口。
