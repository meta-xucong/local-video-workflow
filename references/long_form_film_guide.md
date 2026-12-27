# 长片多段链式生成指南（短片/成片 90s 级）

> 来源：2026-12-09《门后》v1→v2 两轮 90s 短片实战沉淀。适用场景：N 段 × 15s（360 帧 @ 24fps）H3 视频，段间帧级链式衔接，最终 ffmpeg 无损合并成片。v2 实测 6 段全流程 3 小时跑完（S0 图 15s + 每段 25–50 分钟）。

> **⚠️ 2026-12-22 补注（BTD v6 复盘）**：本指南描述的是**路线 A（链式拼接）**。v6 改走**路线 B（独立段 + 合成器）**，代价是接缝割裂由剪辑层承担。两条路线的取舍、以及"360 帧 ≠ 15s 可用素材"的稳定窗口问题，见 [scene-stability-and-editing.md](scene-stability-and-editing.md) §2.4/§1。**开工前先选路线**——路线 A 的段内连贯靠帧级衔接保证，路线 B 的流畅度靠剪辑语法保证，不能混着期待。

---

## 1. 链式衔接机制

- 每段生成后提取**最后一帧**，写入下一段设计 JSON 的 `first_frame`。
- 提取命令（注意取尾部，不是 seek 到 0）：
  ```
  ffmpeg -y -sseof -0.3 -i <seg.mp4> -update 1 -frames:v 1 <lastframe.png>
  ```
- 链式不变量：`段 n 尾帧 == 段 n+1 首帧`，合并后接缝处零跳帧。
- 设计 JSON 里 `first_frame` 写**绝对路径**（h3_run 上传前会校验）。

### 1.1 首帧注入通道（2026-12-28 sulphur3 复盘：几何锚定修复）

`h3_run.apply_images` 把锚点图注入 ComfyUI 图有**两条通道**，缺一不可：

1. **条件引导通道**（AddGuide 链）：`MiniMaxH3AddGuide` 把图 VAE-encode 进
   `minimax_keyframes` conditioning，链尾接 BasicGuider。这是**弱引导**——模型可以
   无视它。
2. **几何锚定通道**（ImageToVideo 直连）：`MiniMaxH3ImageToVideo` 的 `first_frame` /
   `last_frame` 输入（节点源码注释："geometry anchor: plain stretch to canvas"，还会进
   `clip.tokenize(prompt, images=...)`）。这是**硬约束**——图直接成为 latent 的几何锚。

**v2.2 之前的缺陷**：Sulphur 工作流模板里 ImageToVideo 的 `first_frame` 输入是悬空的
（`link: null`），`apply_images` 只把首帧送进 AddGuide 链。于是首帧只是弱引导，模型在段内
zoom-out 重建宽景时**凭空生成新脸**（ sulphur3 sc2 f120–128 实测），链式传的特写尾帧没有
脸可锚，每段重建一次脸就漂移一次。

**修复**（`h3_run.py` `apply_images`，`if not refs:` 分支）：`first_frame`/`last_frame`
在保留 AddGuide 链的同时，**同时直连进 ImageToVideo 的几何锚定输入**：

```python
if not refs:
    if args.first_frame:
        h['first_frame'] = load(args.first_frame)
    if args.last_frame:
        h['last_frame'] = load(args.last_frame)
```

ref 模式下 ImageToVideo 被 ReferenceToVideo 替换删除，跳过直连（ref 槽位已含锚点图）。

**修复后实测**（sulphur3 sc2/sc3 重跑）：
- ✅ glyph 乱码消失（几何锚定让模型不再自由重建）
- ✅ sc2/sc3 共享同一张脸（链式身份连续）
- ⚠️ **zoom-out 重建宽景仍是模型行为**——几何锚定锚的是 frame 0 的几何，但 H3 在段内
  仍会推/拉镜头。彻底锁景别见 §1.2。

### 1.2 景别锁定（zoom 重建是模型行为，提示词/几何锚定都只能部分约束）

sulphur3 实测：链式首帧是极限特写时，模型在段内 zoom-out 重建宽景（sc2 f64 起 48→130），
或从宽景 zoom-in 推回特写（sc3 f96 起 117→183）。三条防线，按强度排序：

1. **链式帧取"目标景别"帧**（最稳）：每段末帧不取 f191，而取该段**最接近目标景别**的
   帧（如全程想要宽景就取宽景帧）。首帧带脸 + 带目标景别，模型不用重建。代价：段内有
   zoom 呼吸感，但脸锁住。
2. **提示词镜头锁定句**（部分有效）：`固定机位,全程保持首帧的景别与构图,不推近不拉远,
   不重建宽景,人物形象与首帧完全一致`。sulphur3 实测**没阻止 zoom**，但配合几何锚定
   消了 glyph。
3. **refs 参考图锁身份**（模型层防线）：`MiniMaxH3ReferenceToVideo` ref 槽位放目标景别
   的参考图，身份不依赖首帧。sulphur profile 目前 `validate_profile` 禁 refs
   （"does not claim ref2va support"），需放开 + `model` 写 ref2va 权重。

**判据**：每段生成后抽帧看**首帧 vs 中段 vs 尾帧的景别/脸**是否一致；亮度曲线
（64×64 均值）能标出 zoom 转折点（宽景 ~90–130，特写 ~150–180）。

## 2. 接缝丝滑纪律（v1 教训：S1→S2 拼接刺眼）

v1 刺眼的根因：相邻两段是**不同场景/机位**（卧室门口侧脸特写 → 走廊捋发动作），帧级衔接再准也只是"同一帧接了两个不同镜头"。v2 四条原则：

1. **段头「接上一帧：…」**：每段 prompt 开头用一句话精确复述上一段尾帧的状态（人物姿势、位置、镜头关系），之后只描述**增量动作**。不要复述整个场景。
2. **相邻段留在同一场景**：跨段切换发生在段内（一个连续运镜内完成空间移动），不发生在接缝处。v2 的 S3 就是范例——深吻中镜头倒退跟拍，从玄关一路退进卧室，空间切换在段内完成。
3. **每段一个连续运镜**：微推 / 横移 / 倒退跟拍 / 下摇 / 环绕 / 下移，每段只选一种，**段内禁止切镜**。段内切镜 = 一次运镜中断 = 接缝观感割裂。
4. **人物服装跨段连续**：脱衣进度是单调的（开衫→背心→全裸），每段 prompt 明确"此刻她穿什么/褪到哪"。

## 3. 防远景脸崩纪律（v1 教训：S1 f120–f168 小脸崩坏）

崩坏机理：远景小脸 + 段内机位变化 → H3 的参考身份约束在低分辨率脸部区域失效。五条纪律：

1. **远景只给背影/后脑勺**。v2 唯一远景段（S2 玄关跟拍）中女主全程背对镜头，脸只在近景出现。
2. **脸尽量中近景**。人物占画面高度 ≥ 1/3 时脸部才有足够像素维持身份。
3. **每段 prompt 段头写身份锚定句**：如"女主：25岁，齐肩黑直发，细金属框眼镜，圆润脸型。男主：26岁，黑短发"——每段都写，不靠参考图单独扛。
4. **refs 四件套**：女主参考图 + 男主参考图 + 两人着装参考图，每段都带。refs 非空时 `model` 必须写 `minimax_h3_ref2va_pruned_int8_convrot.safetensors`（qwen_pipeline 硬校验）。
5. **开场图锚定**：第一段用 Qwen-Image 生成开场静帧作为 `first_frame`（1280×768，steps 24，cfg 3.5），整条链的身份/场景/光线从这张图起锚。

## 4. 人物数量锁（v2 教训：S1/S4 人物复制三人同框）

### 4.1 失效机理

H3 在**双人场景**中会"重绘"人物：模型把 prompt 里的角色描述当成独立人物实例，运镜/动作变化时复制出第三个身体。v2 实测两处：

- **S1 f~105–175**：走廊门开——左侧灰开衫女主背影 + 门内米色开衫女主正面 + 男主 = **三人同框**。模型把「她开门」理解成「另一个人开门」。
- **S4 f~100–150**：深吻段——两个黑 T 男主同时压在女主身上 = **三人同框**。

触发条件（同时满足）：① 双人同框；② prompt 只描述外观没写人数；③ 段内有身份/动作变化（开门、深吻、脱衣）触发重绘。

### 4.2 五道防线

1. **人数锁句（必写，位置固定）**：每段 prompt 的身份锚定句前加一句——
   > 「全片只有两个人：女主（她）和男主（他），画面中任何时刻都只有这两个人，不得出现第三个人。」
   放在段头，紧跟「接上一帧：…」之后。
2. **位置锁定**：身份锚定句后紧跟每人的位置/朝向，让模型把"她/他"绑定到具体身体：
   > 「男主：26岁，黑短发，黑T恤灰短裤，提塑料袋，站在门外走廊。女主：25岁，齐肩黑直发，细金属框眼镜，米色开衫白背心，站在门内。」
3. **动作主语唯一**：动作描述只写"他/她"，不写人名或第三人称；每段 prompt 通读一遍确认没有「男人/女人/她/他」混用导致模型以为是两个人。
4. **服装变化 = 同一人**：脱衣/换装进度在段内单调推进时，prompt 写「她的开衫滑落到手肘」而不是「她脱下开衫」——后者容易被理解成"另一个人穿着开衫"。
5. **refs 四件套不变**：人数锁是 prompt 层防线，refs 是模型层防线，两者都要。

### 4.3 验收：蒙太奇数人法

每段生成后抽蒙太奇（每 15 帧一帧，6×4 或 6×3 拼图），逐格数**人头/身体**：

```
ffmpeg -y -i <seg.mp4> -vf "select='not(mod(n\,15))',scale=320:180,tile=6x4" -frames:v 1 montage.png
```

- 任何一格出现 **≥3 个人头/身体** → 该段有人物复制，记录帧号区间。
- 疑似帧用单帧抽取放大确认（`select=eq(n\,<f>)`，一次一帧）。
- 重点盯**身份/动作变化区**（开门、深吻、脱衣、环绕运镜中段）——复制高发区。

### 4.4 返工策略

- 复制段重跑时，prompt 加人数锁 + 位置锁定，**seed 换新**（如 20261221）。
- **链式重跑**：该段重跑 → 提取新尾帧 → 后续所有段依次重跑（每段 25–50 min）。
- **尾帧锚定单段重跑**（h3_run 支持 `last_frame` 字段）：用「旧首帧 + 旧尾帧」双锚定只重跑复制段，省时间；但双锚定对中间动作的约束力弱于链式，出片后必须蒙太奇复核。
- 重跑后接缝检查：新段尾帧 vs 下一段 f30。

## 5. 语言纪律（用户要求：人物只说中文）

- 每段 prompt 末尾加一句：**「人物如有声音只说中文」**（H3 是音视频联合生成，不写会冒出日语/韩语语气词）。
- 开场图 negative 加 `文字、水印、日文、韩文`，防止画内出现非中文文字。
- 设计 JSON 含中文 → **必须用 Python 写/读**（`python -X utf8` + `json.dump(ensure_ascii=False)`）。PowerShell `Get-Content -Raw | ConvertFrom-Json` 会按 GBK 读成乱码（v1 实际踩过）。

## 6. 链式 runner 模式

工作区已验证脚本：`run_film_v3_chain.ps1`（当前权威模式；`run_film_v2_chain.ps1`、`run_short_chain.ps1` 为历史脚本，已升级为同一模式）。流程：

```
S0 图（qwen_img_run.py --design-file，独立事务）→ 复制到 outputs
for n in 1..N:
  patch first_frame（n≥2，Python UTF-8）
  start_stage()            # ComfyUI 必须离线 → do_release() 卸载 Ollama → start_comfy_exclusive() 写一次性 ticket 并启动
  qwen_pipeline.py --design-file <json> --timeout 7200 --hold-gpu
  找 stage_started_ns 之后的新 <prefix>*.mp4 → 复制进 outputs
  finish_stage()           # 停 ComfyUI → 确认离线 + 物理显存 ≥27000 MiB
  提取尾帧 → outputs/v3_s<n>_lastframe.png
  抽 9 帧诊断图（f30/72/108/144/180/216/252/288/330）
合并（仍持锁）：concat 列表 + ffmpeg -f concat -safe 0 -c copy
链尾：chain_session 确认 ComfyUI 离线 + 显存 ≥27000 + Ollama 端口/进程清空 → 回召 Qwen4
```

要点：
- **共享 OS 锁贯穿整条链**：`chain_session()` 持锁，子进程 `--hold-gpu` 校验父锁；段间不再各自 recall，只有链尾统一回召。
- **任何失败即停链**：stage 失败、输出缺失、finish 未确认、合并失败都抛异常中止剩余段并跳过合并，不回退到手动模式。
- **freshness 过滤**：只接受 `mtime_ns >= stage_started_ns` 的 mp4，防止上一轮旧输出被误收。
- **先复制视频再 finish_stage**：ComfyUI 停止失败也不丢输出/尾帧。
- **后台 job 启动 .ps1**：`powershell.exe -NoProfile -ExecutionPolicy Bypass -File <path>`（job shell 里 `pwsh` 不一定在 PATH）。
- **一次只跑一个 ffmpeg 调用**：`select=eq(n,30)+eq(n,72)+... -vsync vfr` 多图提取实测无输出，改为每个帧号一次调用。
- **concat 列表**用 `[System.IO.File]::WriteAllLines` 写 `file '<绝对路径>'` 行；不要在双引号字符串里做 `-replace`（ParserError）。
- 耗时参考：720p/360 帧每段 25–50 分钟；15s 段总预算 5–6h（含切换开销）。
- 「⚠️ 未安全回召 Qwen4」/「未确认卸载」类警告是**安全失败**：立即停链，不进下一段、不合并、不回退手动模式；查 `vram_scheduler.py status` 与 8199 控制台，保留现场人工排查（见 troubleshooting.md）。

## 7. 验收方法

### 7.1 逐段抽帧诊断
每段抽 9 帧（f30/72/108/144/180/216/252/288/330），重点看**中段**（f108–f216）的脸——v1 崩坏就在 f120–f168。

### 7.2 拼接触诊图（xstack 3×3）
```
ffmpeg -y -i f1 ... -i f9 -filter_complex "[0][1][2][3][4][5][6][7][8]xstack=inputs=9:layout=0_0|w0_0|w0+w1_0|0_h0|w0_h0|w0+w1_h0|0_h0+h3|w0_h0+h3|w0+w1_h0+h3" sheet.png
```
⚠️ 两个坑：
- `tile=3x3` 只接受**单输入**（先拼成视频流再 tile），9 张图直接喂 tile 报 "More input link labels specified"。用 `xstack`。
- layout 表达式含 `|`，经 `.cmd` 包装器或 `subprocess` 传参可能被 cmd.exe 吃掉（报 `'w0_0' is not recognized`）。**直接调 ffmpeg.exe 全路径**（本机：`C:\Users\Administrator\AppData\Local\CodexAppManager\usb-codex-home\codex-agent-kit\runtime\ffmpeg\ffmpeg-n9.0-latest-win64-lgpl-shared-9.0\bin\ffmpeg.exe`）。

### 7.3 接缝检查
每对相邻段：`段 n 尾帧` vs `段 n+1 f30`，9 格拼图逐对看构图/姿态/光线是否连续。

### 7.4 成片校验
```
ffprobe -v error -show_entries format=duration -of default=nw=1:nk=1 <film.mp4>
```
90s 片应 ≈ 90.5s / 2172 帧（6×360）。

## 8. 已知残留瑕疵（H3 18 步采样正常波动，接受即可）

- 身体交叠段偶有**衣摆/短裤穿模**（v2 S5 f216 男主黑 T 下摆）。
- 高潮段两人交叠处偶有**解剖细节模糊**。
- 两者不影响整体观感；重生成成本高（25–50 min/段），除非用户点名才返工。

### 8.1 ⚠️ 2026-12-22 修订：18 steps 不只是"正常波动"

v2 把中段瑕疵归为"18 步采样正常波动，接受即可"。**v6 实测推翻了这个结论**：Sulphur-3 W4A8 在 18–24 steps 下会**时间单调劣化**——sc0 在 5.4s 起块状马赛克、6.2s 起整体像素化崩塌并冒出 `Mpictie` 水印，**每段 15s 只有前 5–9s 干净**。v6 六段 90.5s 素材最终只用了 34.4s（38%）。

判据与测量方法见 [scene-stability-and-editing.md](scene-stability-and-editing.md) §1。要点：

- **18 steps 偏低**，24–30 为可信区间；窗口仍短则怀疑 W4A8 量化，试 W8/FP8。
- **每段生成后必测稳定窗口**（无滤镜 dump + 二分），再定 trim 边界——不要默认 360 帧全可用。
- **窗口 ≤8s 时把 `length` 降到 192–240 帧**，省 30–46% GPU 时间。
- 链式路线 A 下窗口问题更隐蔽：段 n 尾帧被钉进段 n+1 的首帧，**崩坏的尾帧会污染整条链**。每段生成后先测窗口再提取尾帧。

## 9. 设计 JSON 模板（链式段）

```json
{
  "prompt": "接上一帧：<上段尾帧状态一句话>。全片只有两个人：女主（她）和男主（他），画面中任何时刻都只有这两个人，不得出现第三个人。<身份锚定句+位置锁定>。<增量动作：主语只用他/她>。<运镜：一个连续动作>。<光线氛围>。人物如有声音只说中文。",
  "negative": "",
  "model": "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
  "length": 360, "width": 1280, "height": 720,
  "steps": 18, "lora_strength": 1.0,
  "seed": 20261211,
  "prefix": "H3_filmV2_S1",
  "first_frame": "<绝对路径.png 或 null>",
  "refs": ["<女主参考>", "<男主参考>", "<女主着装>", "<男主着装>"]
}
```

种子按段递增（20261211–20261216），prefix 按段命名，方便 `Find-Latest <prefix>*.mp4` 定位输出。