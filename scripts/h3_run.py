# -*- coding: utf-8 -*-
r"""
MiniMax H3 会话直控生成脚本
自动完成: 服务检查/启动 -> 工作流 UI->API 转换 -> 提交 -> 轮询 -> 输出视频路径

用法:
  python h3_run.py                          # 工作流默认参数
  python h3_run.py --prompt "描述"           # 自定义提示词
  python h3_run.py --seed 123 --steps 18 --length 56 --width 768 --height 432
  python h3_run.py --lora-strength 0.8      # LoRA 强度 (0-2)
  python h3_run.py --watch                  # 显示采样进度
  python h3_run.py --prefix MYTEST          # 输出文件前缀
  python h3_run.py --first-frame D:\a.png   # 首帧图
  python h3_run.py --last-frame D:\b.png    # 尾帧图
  python h3_run.py --keyframe D:\c.png:24   # 关键帧图 (帧号), 可重复
  python h3_run.py --ref D:\s1.png --ref D:\s2.png   # 场景参考图, 可重复 (可与首尾帧/关键帧混用)
  python h3_run.py --negative "模糊, 低质量"          # 负面提示词 (追加为 "--" 段)
退出码: 0 成功 / 2 服务无法启动（--require-ready 下表示服务未就绪）
        / 1 提交失败 / 3 服务崩溃 / 4 超时
"""
import json, urllib.request, urllib.error, time, sys, argparse, os, uuid
from gpu_coordination import COMFY_URL as BASE, TICKET_FILE, open_api
from gpu_coordination import gpu_submission_fence
from gpu_handoff import (mark_submission_started, mark_submission_terminal,
                         terminal_history_result, confirmed_admission_rejection)
from gpu_render import check_submit, run_render
SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WF_PATH = os.path.join(SKILL_DIR, 'assets', 'H3_with_lora_workflow.json')
OUTPUT_DIR = r'D:/Comfy-Desktop/ComfyUI-Installs/ComfyUI (1)/ComfyUI/output'

CONNECTABLE = ('MODEL','CLIP','VAE','IMAGE','AUDIO','LATENT','CONDITIONING','VIDEO',
               'NOISE','GUIDER','SAMPLER','SIGMAS','UINT8','WEAK_REF','CLIP_VISION',
               'CONTROL_NET','UPSCALE_MODEL','CLIP_VISION_OUTPUT','AUDIO_ENCODER')

def get(url, timeout=15):
    with open_api(url, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))

def find_video(entry):
    """从 history 条目中提取 SaveVideo 输出文件列表"""
    found = []
    for node_out in entry.get('outputs', {}).values():
        for items in node_out.values():
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict) and 'filename' in it:
                        found.append((it['filename'], it.get('subfolder', ''),
                                      it.get('type', 'output')))
    return found

def report_video(fv):
    for fn, sub, typ in fv:
        print(f'\n📹 {fn}')
        print(f'   本地: {OUTPUT_DIR}/{sub}/{fn}'.replace('//', '/'))
        print(f'   在线: {BASE}/view?filename={urllib.request.quote(fn)}'
              f'&subfolder={urllib.request.quote(sub)}&type={typ}')

def ui_to_api(wf, obj_info):
    """UI 格式工作流 -> ComfyUI API prompt 格式
    连接型 input 填 [from_node_id, from_slot]; widget 值按 schema 顺序消费 widgets_values"""
    links = {l[0]: l for l in wf['links']}
    prompt = {}
    for node in wf['nodes']:
        nid, ntype = str(node['id']), node['type']
        info = obj_info.get(ntype)
        if info is None:
            raise RuntimeError(f'节点类型 {ntype} 不存在于本机 ComfyUI')
        schema = info['input']
        all_sec = {}
        for sec in ('required', 'optional'):
            all_sec.update(schema.get(sec, {}))
        inputs = {}
        ui_in = {i.get('name'): i.get('link') for i in node.get('inputs', [])}
        for name, spec in all_sec.items():
            t = spec[0] if isinstance(spec, list) else spec
            if isinstance(t, str) and t in CONNECTABLE:
                lid = ui_in.get(name)
                if lid is not None:
                    lk = links[lid]
                    inputs[name] = [str(lk[1]), lk[2]]
        wvs = node.get('widgets_values', [])
        if isinstance(wvs, dict):
            for k, v in wvs.items():
                if k in all_sec and k not in inputs:
                    inputs[k] = v
        else:
            i = 0
            for name, spec in all_sec.items():
                t = spec[0] if isinstance(spec, list) else spec
                if isinstance(t, str) and t in CONNECTABLE:
                    continue
                if i < len(wvs):
                    inputs[name] = wvs[i]
                i += 1
        prompt[nid] = {'class_type': ntype, 'inputs': inputs}
    return prompt

IMAGE_EXTS = ('.png', '.jpg', '.jpeg', '.webp')

def check_image(path):
    """校验本地图片路径; 返回绝对路径, 不合格则抛 ValueError"""
    p = os.path.abspath(path)
    if not os.path.isfile(p):
        raise ValueError(f'图片不存在: {p}')
    if os.path.splitext(p)[1].lower() not in IMAGE_EXTS:
        raise ValueError(f'图片格式不支持 (仅 png/jpg/jpeg/webp): {p}')
    return p

def upload_image(path):
    """上传到 ComfyUI input 目录 (/upload/image), 返回服务端文件名"""
    import uuid
    boundary = uuid.uuid4().hex
    name = 'h3skill_' + uuid.uuid4().hex[:8] + '_' + os.path.basename(path)
    with open(path, 'rb') as f:
        data = f.read()
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; '
            f'filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode('utf-8') \
        + data \
        + (f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="overwrite"\r\n\r\n'
           f'true\r\n--{boundary}--\r\n').encode('utf-8')
    req = urllib.request.Request(f'{BASE}/upload/image', data=body,
                                 headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
    with open_api(req, timeout=60) as resp:
        return json.loads(resp.read().decode('utf-8'))['name']

def apply_images(prompt, args, obj_info):
    """把首帧/尾帧/关键帧/参考图注入 API prompt。两类通道可自由组合:
    - 锚点类 (首帧/尾帧/关键帧): 统一走 MiniMaxH3AddGuide 链, 链尾接 BasicGuider
      (first_frame=frame_idx 0, last_frame=末帧, 其余关键帧按 frame_idx 串联)
    - 参考类 (refs): 替换为 MiniMaxH3ReferenceToVideo, prompt 用 <Picture i> 指代;
      其 conditioning 接管 guider 的 positive, latent 链 (latent/latent_image) 一并重接,
      保留的 ImageToVideo 随即删除 (官方 multiframe_reference 模板接线)
    两类同时给时: 参考图进 ref 槽位 (身份/风格/场景), 锚点类仍走 AddGuide 通道。
    参考图总数 = refs + 锚点类图片数 (每个锚点图也占一个 ref 槽位), 上限 9。"""
    if not (args.first_frame or args.last_frame or args.keyframe or args.ref):
        return
    refs = args.ref or []
    # 参考槽位总数 = refs + 锚点类图片数 (每个锚点图也进一个 ref 槽位);
    # 在任何上传/建节点之前检查, 超限不浪费上传
    anchor_count = sum(1 for v in (args.first_frame, args.last_frame) if v) + len(args.keyframe)
    if len(refs) + anchor_count > 9:
        raise ValueError(f'参考图槽位共 9 个 (ref_image_0..8): refs {len(refs)} 张 + '
                         f'锚点类图片 {anchor_count} 张, 超出上限')
    h3 = [nid for nid, d in prompt.items() if d['class_type'] == 'MiniMaxH3ImageToVideo']
    if len(h3) != 1:
        raise ValueError('工作流中 MiniMaxH3ImageToVideo 节点数量异常')
    h3id = h3[0]
    h = prompt[h3id]['inputs']

    def new_id():
        return str(max(int(k) for k in prompt) + 1)

    def load(path):
        nid = new_id()
        prompt[nid] = {'class_type': 'LoadImage',
                       'inputs': {'image': upload_image(check_image(path))}}
        return [nid, 0]

    # 锚点通道: ImageToVideo 保留 (first/last_frame 直接输入 + latent 来源),
    # 所有锚点图 (首帧/尾帧/关键帧) 统一走 AddGuide 链:
    #   positive = [h3id, 0] (ImageToVideo conditioning), latent = [h3id, 1]
    # 参考通道: ReferenceToVideo 纯 ref 槽位 (身份/风格/场景), 无 first/last_frame,
    # 其 conditioning + latent 链经下游重连接管 guider 的 positive 与采样 latent,
    # 保留的 ImageToVideo 随即删除
    anchor_specs = []
    if args.first_frame:
        anchor_specs.append((args.first_frame, 0))
    if args.last_frame:
        anchor_specs.append((args.last_frame, None))  # None = 视频末帧
    anchor_specs += args.keyframe
    # 几何锚定: first/last_frame 同时直连进 ImageToVideo 的 first_frame/last_frame
    # 输入 (节点源码: "geometry anchor: plain stretch to canvas" + 进 clip.tokenize
    # 的 images)。AddGuide 只是弱条件引导, 模型可无视它重建镜头; 直连几何锚定后
    # 首帧/尾帧成为 latent 的硬约束, 段内不再 zoom-out 重建宽景/换脸。
    # 仅 ImageToVideo 模式有效 (ref 模式下 ImageToVideo 被删除, 跳过)。
    if not refs:
        if args.first_frame:
            h['first_frame'] = load(args.first_frame)
        if args.last_frame:
            h['last_frame'] = load(args.last_frame)
    if refs:
        if len(refs) > 9:
            raise ValueError('参考图最多 9 张')
        info = obj_info.get('MiniMaxH3ReferenceToVideo')
        if info is None:
            raise ValueError('本机 ComfyUI 不含 MiniMaxH3ReferenceToVideo 节点')
        schema = {}
        for sec in ('required', 'optional'):
            schema.update(info['input'].get(sec, {}))
        keys = sorted(k for k in schema if k.startswith('ref_images.'))
        if len(keys) < len(refs):
            # 动态输入键名未从 object_info 解析出时, 按 ComfyUI autogrow 约定回退
            keys = [f'ref_images.ref_image_{i}' for i in range(len(refs))]
        inputs = {'clip': h['clip'], 'prompt': h['prompt'], 'width': h['width'],
                  'height': h['height'], 'length': h['length'], 'ref_image_size': 'match'}
        if 'vae' in h:
            inputs['vae'] = h['vae']
        if 'audio_vae' in h:
            inputs['audio_vae'] = h['audio_vae']
        # 先建 LoadImage 节点 (load 内部用 new_id), 再给 ReferenceToVideo 分配 id,
        # 否则两者会拿到同一个 id, LoadImage 被 ReferenceToVideo 覆盖
        for key, path in zip(keys, refs):
            inputs[key] = load(path)
        ref_nid = new_id()
        prompt[ref_nid] = {'class_type': 'MiniMaxH3ReferenceToVideo', 'inputs': inputs}
        # 下游重连: conditioning 类输入 (positive/conditioning) 与 latent 链
        # (latent/latent_image) 一律改指向 ReferenceToVideo —— 官方 multiframe_reference
        # 模板接线: ref 模式下 ReferenceToVideo 是唯一 conditioning + latent 来源,
        # 保留的 ImageToVideo 随即删除 (AddGuide 的 latent 也接 ReferenceToVideo,
        # 否则 DiT 收到缺 ref 信息的 latent 会 shape 崩溃)
        for nid, d in prompt.items():
            for k, v in d['inputs'].items():
                if isinstance(v, list) and len(v) == 2 and v[0] == h3id:
                    if k in ('positive', 'conditioning'):
                        d['inputs'][k] = [ref_nid, v[1]]
                    elif k in ('latent', 'latent_image'):
                        d['inputs'][k] = [ref_nid, v[1]]
        del prompt[h3id]
        h3id, h = ref_nid, prompt[ref_nid]['inputs']

    if anchor_specs:
        length = h['length']
        # latent 来源: 混合模式下用 ReferenceToVideo 的 latent (官方模板接线,
        # 含 ref 信息); 纯参考模式 h 已是 ReferenceToVideo, 同样成立
        latent_src = ref_nid if refs else h3id
        prev = [h3id, 0]
        for path, idx in anchor_specs:
            if idx is None:  # 尾帧: 取视频最后一帧 (length 已被 apply_overrides 覆盖)
                idx = length - 1
            if not 0 <= idx < length:
                raise ValueError(f'关键帧 frame_idx={idx} 超出视频范围 0-{length - 1}')
            nid = new_id()
            prompt[nid] = {'class_type': 'MiniMaxH3AddGuide',
                           'inputs': {'positive': prev, 'vae': h['vae'],
                                      'latent': [latent_src, 1], 'image': None,
                                      'frame_idx': idx}}
            # image 的 LoadImage 在 AddGuide 节点之后建, 否则 new_id 冲突
            # (load 内部 new_id 会拿到同一个 nid, 被 AddGuide 节点覆盖)
            prompt[nid]['inputs']['image'] = load(path)
            prev = [nid, 0]
        guiders = [d for d in prompt.values() if d['class_type'] == 'BasicGuider']
        if not guiders:
            raise ValueError('工作流中没有 BasicGuider 节点，无法接入关键帧')
        for d in guiders:
            # BasicGuider 的 API 输入名是 conditioning (CFGGuider 才叫 positive)
            key = 'conditioning' if 'conditioning' in d['inputs'] else 'positive'
            d['inputs'][key] = prev

    # 参考通道需要 ref2va 权重: 未显式指定 --model 时自动切换 (显式指定则尊重)
    if refs and not args.model:
        for d in prompt.values():
            if d['class_type'] == 'UNETLoader':
                d['inputs']['unet_name'] = 'minimax_h3_ref2va_pruned_int8_convrot.safetensors'
                print('ℹ️ 参考图模式: 未指定 --model, 自动切换到 ref2va '
                      '(minimax_h3_ref2va_pruned_int8_convrot.safetensors)')

def apply_overrides(prompt, args):
    for nid, data in prompt.items():
        ct, inp = data['class_type'], data['inputs']
        if ct in ('MiniMaxH3ImageToVideo', 'MiniMaxH3ReferenceToVideo'):
            if args.prompt:    inp['prompt'] = args.prompt
            if args.width:     inp['width'] = (args.width + 31) // 32 * 32
            if args.height:    inp['height'] = (args.height + 31) // 32 * 32
            if args.length:    inp['length'] = args.length
        elif ct == 'LoraLoader':
            if args.lora_strength is not None:
                inp['strength_model'] = args.lora_strength
                inp['strength_clip'] = args.lora_strength
        elif ct == 'UNETLoader':
            if args.model:     inp['unet_name'] = args.model
        elif ct == 'BasicScheduler':
            if args.steps:     inp['steps'] = args.steps
            if args.scheduler: inp['scheduler'] = args.scheduler
        elif ct == 'KSamplerSelect':
            if args.sampler:   inp['sampler_name'] = args.sampler
        elif ct == 'RandomNoise':
            if args.seed is not None: inp['noise_seed'] = args.seed
        elif ct == 'SaveVideo':
            inp['filename_prefix'] = args.prefix

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--prompt', default=None, help='视频内容描述')
    ap.add_argument('--negative', default=None,
                    help='负面提示词 (H3 无独立负面节点, 以 "\\n\\n--\\n\\n" 段追加到 prompt 末尾)')
    ap.add_argument('--require-ready', action='store_true',
                    help='服务未就绪时退出，不自动启动 ComfyUI')
    ap.add_argument('--width', type=int, default=None, help='宽度 (默认 768, 自动吸附到 32 的倍数)')
    ap.add_argument('--height', type=int, default=None, help='高度 (默认 432, 自动吸附到 32 的倍数)')
    ap.add_argument('--length', type=int, default=None, help='帧数 (默认 56 = 2.3s@24fps)')
    ap.add_argument('--seed', type=int, default=None)
    ap.add_argument('--steps', type=int, default=None, help='采样步数 (默认 18)')
    ap.add_argument('--sampler', default=None, help='采样器 (默认 euler)')
    ap.add_argument('--scheduler', default=None, help='调度器 (默认 simple)')
    ap.add_argument('--lora-strength', type=float, default=None, help='LoRA 强度 model+clip 同时设置 (0-2)')
    ap.add_argument('--model', default=None,
                    help='H3 扩散模型文件名 (UNETLoader), 如 minimax_h3_ref2va_pruned_int8_convrot.safetensors; '
                         '参考图模式需要 ref2va 模型 (未指定时自动切换)')
    ap.add_argument('--prefix', default='H3_run', help='输出文件名前缀')
    ap.add_argument('--watch', action='store_true', help='实时显示采样进度')
    ap.add_argument('--first-frame', default=None, help='首帧图片本地路径')
    ap.add_argument('--last-frame', default=None, help='尾帧图片本地路径')
    ap.add_argument('--keyframe', action='append', default=[], metavar='PATH:FRAME_IDX',
                    help='关键帧图片与帧号, 可重复, 如 C:\\a.png:24')
    ap.add_argument('--ref', action='append', default=[], metavar='PATH',
                    help='场景参考图本地路径, 可重复 (最多 9 张; 可与首尾帧/关键帧混用)')
    ap.add_argument('--timeout', type=int, default=7200,
                    help='生成轮询超时 (默认 7200s; 1080p/240 帧实测约 47 分钟)')
    ap.add_argument('--no-scheduler', action='store_true',
                    help='[已停用] 旧 1.0 手动模式开关，传入即报错')
    ap.add_argument('--hold-gpu', action='store_true', help='仅供持有父级 GPU 锁的长链调用')
    args = ap.parse_args()
    if args.timeout <= 0:
        ap.error('timeout 必须为正整数')
    if args.no_scheduler:
        ap.error('--no-scheduler 已停用：三模型硬互斥下所有提交都必须走调度器')
    _, code = run_render(lambda: generate(args), scheduled=True,
                         require_ready=args.require_ready, hold_gpu=args.hold_gpu,
                         tracks_submission=True)
    return code


def generate(args):
    with open(WF_PATH, encoding='utf-8') as f:
        wf = json.load(f)
    obj_info = get(f'{BASE}/object_info')
    prompt = ui_to_api(wf, obj_info)
    # 负面提示词: H3 无独立负面节点, 追加为 "--" 分隔段 (官方负面写法惯例)
    if args.negative and args.negative.strip():
        args.prompt = (args.prompt or '') + '\n\n--\n\n' + args.negative.strip()
    apply_overrides(prompt, args)
    # 解析 --keyframe PATH:IDX (Windows 盘符含冒号, 从右侧切分)
    keyframes = []
    for kf in args.keyframe:
        path, _, idx = kf.rpartition(':')
        if not path or not idx.lstrip('-').isdigit():
            print(f'❌ --keyframe 格式应为 PATH:FRAME_IDX, 实际: {kf}')
            sys.exit(1)
        keyframes.append((path, int(idx)))
    args.keyframe = keyframes
    try:
        apply_images(prompt, args, obj_info)
    except ValueError as e:
        print(f'❌ 图片参数错误: {e}')
        sys.exit(1)

    for nid, d in prompt.items():
        if d['class_type'] in ('MiniMaxH3ImageToVideo', 'MiniMaxH3ReferenceToVideo'):
            i = d['inputs']
            mode = '参考模式' if d['class_type'] == 'MiniMaxH3ReferenceToVideo' else '首尾帧模式'
            print(f"[{mode}] prompt: {i['prompt'][:70]}...")
            print(f"尺寸: {i['width']}x{i['height']}  帧数: {i['length']}")
        elif d['class_type'] == 'LoraLoader':
            print(f"LoRA: {d['inputs']['lora_name']}  强度: {d['inputs']['strength_model']}")
        elif d['class_type'] == 'UNETLoader':
            print(f"模型: {d['inputs']['unet_name']}")
        elif d['class_type'] == 'BasicScheduler':
            samp = next((v['inputs'].get('sampler_name') for v in prompt.values()
                         if v['class_type'] == 'KSamplerSelect'), '?')
            print(f"参数: {samp} / {d['inputs']['steps']} steps / {d['inputs']['scheduler']}")
        elif d['class_type'] == 'RandomNoise':
            print(f"seed: {d['inputs']['noise_seed']}")

    pid = str(uuid.uuid4())
    payload = json.dumps({'prompt': prompt, 'client_id': 'h3-skill', 'prompt_id': pid}).encode('utf-8')
    try:
        ticket = TICKET_FILE.read_text(encoding='ascii').strip()
    except OSError as exc:
        print(f'❌ GPU scheduler ticket 缺失，拒绝提交: {exc}')
        sys.exit(6)
    req = urllib.request.Request(f'{BASE}/prompt', data=payload,
                                 headers={'Content-Type': 'application/json',
                                          'X-DSH-GPU-Ticket': ticket})
    try:
        with gpu_submission_fence():
            check_submit()
            mark_submission_started(pid)
            try:
                with open_api(req, timeout=30) as resp:
                    result = json.loads(resp.read().decode('utf-8'))
            except urllib.error.HTTPError as e:
                # Read and classify while admission is still fenced. A timeout,
                # malformed body, or server error is never proof of rejection.
                body = e.read(1024 * 1024 + 1)
                detail = None
                if len(body) <= 1024 * 1024:
                    try:
                        detail = json.loads(body)
                    except (ValueError, UnicodeError):
                        pass
                rejected = confirmed_admission_rejection(e.code, detail)
                if rejected:
                    mark_submission_terminal(pid)
                print(f'\n❌ HTTP {e.code}:')
                print(body.decode('utf-8', errors='replace')[:1500])
                sys.exit(1 if rejected else 4)
    except (OSError, ValueError) as exc:
        print(f'❌ 提交响应未确认: {exc}')
        sys.exit(4)
    if not isinstance(result, dict) or result.get('prompt_id') != pid or 'error' in result:
        print('❌ 提交失败:', json.dumps(result, ensure_ascii=False)[:800])
        sys.exit(4)
    print(f'\n✅ 已受理  prompt_id={pid}\n⏳ 生成中...')

    start = time.monotonic()
    deadline = start + args.timeout
    last_pct = -1
    fails = 0          # 轮询连续失败计数
    down_since = None  # 服务持续不可达的起始时间
    DOWN_LIMIT = 300   # 持续不可达超过 5 分钟才判定服务崩溃
    while True:
        time.sleep(4)
        try:
            h = get(f'{BASE}/history/{pid}', timeout=30)
            fails = 0
            down_since = None
        except Exception:
            fails += 1
            if time.monotonic() >= deadline:
                print('❌ 超时：未确认任务终止')
                sys.exit(4)
            # 生成期间 ComfyUI 的 HTTP 接口可能因 GPU 满载而超时, 单次失败不致命
            if fails < 3:
                continue
            if down_since is None:
                down_since = time.time()
            if time.time() - down_since > DOWN_LIMIT:
                print('\n❌ 连接中断超过 5 分钟——ComfyUI 服务可能崩溃。'
                      '重启: schtasks /Run /TN "ComfyUI_H3"')
                sys.exit(3)
            print(f'\n⚠️ 轮询连续失败 ({fails} 次), 等待服务恢复...')
            continue
        if pid not in h:
            if time.monotonic() >= deadline:
                print('❌ 超时：未确认任务终止')
                sys.exit(4)
            continue
        entry = h[pid]
        status = entry.get('status', {})
        s = terminal_history_result(h, pid)
        if args.watch:
            for m in status.get('messages', []):
                if m[0] == 'progress':
                    pct = int(m[1]['value'] / max(m[1]['max'], 1) * 100)
                    if pct > last_pct:
                        print(f'  采样进度 {pct}%')
                        last_pct = pct
        if s == 'success':
            mark_submission_terminal(pid)
            elapsed = int(time.monotonic() - start)
            print(f'\n✅ 生成成功! 耗时 {elapsed}s')
            videos = find_video(entry)
            if not videos:
                print('❌ 生成完成，但未找到输出视频')
                sys.exit(1)
            report_video(videos)
            return videos
        elif s == 'error':
            mark_submission_terminal(pid)
            print('\n❌ 生成失败:')
            print(json.dumps(status, ensure_ascii=False)[:1500])
            sys.exit(1)
        if time.monotonic() >= deadline:
            print('❌ 超时：未确认任务终止')
            sys.exit(4)

if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    sys.exit(main())
