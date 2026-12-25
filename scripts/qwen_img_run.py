# -*- coding: utf-8 -*-
r"""
Qwen-Image 2.1 图片生成脚本 (ComfyUI API 直控)
==============================================
自动完成: 服务检查/启动 -> 提交工作流 -> 轮询 -> 输出图片路径

用法:
  python qwen_img_run.py --prompt "描述"                 # 最简
  python qwen_img_run.py --prompt "..." --width 1344 --height 768
  python qwen_img_run.py --prompt "..." --steps 28 --cfg 3.0 --seed 123
  python qwen_img_run.py --prompt "..." --negative "模糊, 低质量"
  python qwen_img_run.py --prompt "..." --prefix MYIMG   # 输出前缀
  python qwen_img_run.py --design-file design.json       # 设计文件 (CLI 参数优先)
  python qwen_img_run.py --prompt "..." --no-scheduler   # 已停用：传入即报错
  python qwen_img_run.py --prompt "..." --require-ready  # 服务未就绪直接退出
  python qwen_img_run.py --prompt "..." --init-image tail.png --denoise 0.7  # img2img

设计文件字段 (JSON, 均可选, CLI 同名参数优先):
  prompt / negative / width / height / steps / cfg / seed /
  sampler / scheduler / unet / clip / vae / prefix / timeout /
  init_image / denoise

环境变量:
  COMFYUI_URL   http://127.0.0.1:8188
  OLLAMA_URL    http://127.0.0.1:11434  (调度器用)

退出码: 0 成功 / 1 生成失败 / 2 服务未就绪 / 4 超时 / 5 未确认 Qwen4 回召
"""
import argparse
from urllib.parse import quote
import json
import os
import sys
import time
import urllib.request
import urllib.error
import uuid

from gpu_coordination import COMFY_URL as BASE, TICKET_FILE, open_api
from gpu_coordination import gpu_submission_fence
from gpu_handoff import (mark_submission_started, mark_submission_terminal,
                         terminal_history_result, confirmed_admission_rejection)
from gpu_render import check_submit, run_render
SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WF_PATH = os.path.join(SKILL_DIR, 'assets', 'QwenImage_workflow.json')
OUTPUT_DIR = r'D:/Comfy-Desktop/ComfyUI-Installs/ComfyUI (1)/ComfyUI/output'

# 默认模型/CLIP/VAE (与 QwenImage_workflow.json 一致)
DEFAULT_UNET = 'qwen_image_2.1_int8_convrot.safetensors'
DEFAULT_CLIP = 'qwen3vl_8b_int8_convrot.safetensors'
DEFAULT_VAE = 'qwen_image_2.1_vae_bf16.safetensors'
DEFAULT_NEG = 'blurry, low quality, worst quality, jpeg artifacts, watermark, text, signature'

# img2img 节点 id (LoadImage / VAEEncode), 与 KSampler latent_image 重接
INIT_LOAD_ID = '20'
INIT_ENCODE_ID = '21'
DEFAULT_DENOISE = 0.75
IMAGE_EXTS = ('.png', '.jpg', '.jpeg', '.webp')


def get(url, timeout=15):
    with open_api(url, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def find_image(entry):
    """从 history 条目提取 SaveImage 输出"""
    found = []
    for node_out in entry.get('outputs', {}).values():
        for items in node_out.values():
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict) and 'filename' in it:
                        found.append((it['filename'], it.get('subfolder', ''), it.get('type', 'output')))
    return found


def report_image(fi):
    paths = []
    for fn, sub, typ in fi:
        if typ != 'output':
            continue
        local_path = os.path.abspath(os.path.join(OUTPUT_DIR, sub, fn))
        paths.append(local_path)
        print(f'\n🖼️  {fn}')
        print(f'   本地: {local_path}')
        print(f'   在线: {BASE}/view?filename={quote(fn)}'
              f'&subfolder={quote(sub)}&type={typ}')
    return paths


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
    boundary = uuid.uuid4().hex
    name = 'qwenimg_' + uuid.uuid4().hex[:8] + '_' + os.path.basename(path)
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


def build_prompt(args):
    """加载 API 工作流并覆盖参数"""
    with open(WF_PATH, encoding='utf-8') as f:
        prompt = json.load(f)

    # UNETLoader
    if args.unet:
        prompt['1']['inputs']['unet_name'] = args.unet
    # CLIPLoader
    if args.clip:
        prompt['2']['inputs']['clip_name'] = args.clip
    # VAELoader
    if args.vae:
        prompt['3']['inputs']['vae_name'] = args.vae
    # KSampler
    if args.seed is not None:
        prompt['5']['inputs']['seed'] = args.seed
    if args.steps:
        prompt['5']['inputs']['steps'] = args.steps
    if args.cfg is not None:
        prompt['5']['inputs']['cfg'] = args.cfg
    if args.sampler:
        prompt['5']['inputs']['sampler_name'] = args.sampler
    if args.scheduler:
        prompt['5']['inputs']['scheduler'] = args.scheduler
    width = args.width or 1024
    height = args.height or 1024
    for nid in ('12', '4'):  # EmptySD3LatentImage and ModelSamplingFlux
        prompt[nid]['inputs'].update(width=width, height=height)
    for nid, text in (('6', args.prompt), ('7', args.negative or DEFAULT_NEG)):
        node = prompt[nid]['inputs']
        node.pop('prompt', None)
        node['text'] = text
    prompt['9']['inputs']['filename_prefix'] = args.prefix or 'QwenImg'

    # ── img2img: init_image 上传 + LoadImage/VAEEncode 注入 + KSampler 重接 ──
    if getattr(args, 'init_image', None):
        server_name = upload_image(check_image(args.init_image))
        prompt['22'] = {'class_type': 'ImageScale', 'inputs': {
            'image': [INIT_LOAD_ID, 0], 'width': width, 'height': height,
            'upscale_method': 'bicubic', 'crop': 'disabled'}}
        prompt[INIT_LOAD_ID] = {'class_type': 'LoadImage',
                                'inputs': {'image': server_name}}
        prompt[INIT_ENCODE_ID] = {'class_type': 'VAEEncode',
                                  'inputs': {'pixels': ['22', 0],
                                             'vae': ['3', 0]}}
        prompt['5']['inputs']['latent_image'] = [INIT_ENCODE_ID, 0]
        prompt['5']['inputs']['denoise'] = args.denoise if args.denoise is not None else DEFAULT_DENOISE
        print(f'🖼️  img2img: {server_name}  denoise={prompt["5"]["inputs"]["denoise"]}')
    return prompt


def main():
    ap = argparse.ArgumentParser(description='Qwen-Image 2.1 图片生成 (ComfyUI API)')
    ap.add_argument('--design-file', default=None,
                    help='JSON 设计文件 (字段: prompt/negative/width/height/steps/cfg/'
                         'seed/sampler/scheduler/unet/clip/vae/prefix/timeout; CLI 参数优先)')
    ap.add_argument('--prompt', default=None, help='图片描述 (必填, 可由 design-file 提供)')
    ap.add_argument('--negative', default=None, help='负面提示词')
    ap.add_argument('--width', type=int, default=None, help='宽度 (默认 1024)')
    ap.add_argument('--height', type=int, default=None, help='高度 (默认 1024)')
    ap.add_argument('--steps', type=int, default=None, help='采样步数 (默认 20)')
    ap.add_argument('--cfg', type=float, default=None, help='CFG (默认 2.5)')
    ap.add_argument('--seed', type=int, default=None, help='随机种子')
    ap.add_argument('--sampler', default=None, help='采样器 (默认 euler)')
    ap.add_argument('--scheduler', default=None, help='调度器 (默认 simple)')
    ap.add_argument('--unet', default=None, help=f'UNET 文件名 (默认 {DEFAULT_UNET})')
    ap.add_argument('--clip', default=None, help=f'CLIP 文件名 (默认 {DEFAULT_CLIP})')
    ap.add_argument('--vae', default=None, help=f'VAE 文件名 (默认 {DEFAULT_VAE})')
    ap.add_argument('--prefix', help='输出文件名前缀 (默认 QwenImg)')
    ap.add_argument('--timeout', type=int, help='轮询超时秒数 (默认 600)')
    ap.add_argument('--require-ready', action='store_true', help='服务未就绪直接退出')
    ap.add_argument('--no-scheduler', action='store_true',
                    help='[已停用] 旧 1.0 手动模式开关，传入即报错')
    ap.add_argument('--result-file', default=None, help='成功后写入图片路径的 JSON 文件')
    ap.add_argument('--init-image', default=None,
                    help='img2img 初始图 (本地路径; 上传到 ComfyUI input 目录)')
    ap.add_argument('--denoise', type=float, default=None,
                    help=f'img2img 去噪强度 (默认 {DEFAULT_DENOISE}; 仅 --init-image 时生效)')
    ap.add_argument('--hold-gpu', action='store_true',
                    help='链式 runner 子阶段: 父进程已持有 GPU 锁, 不再自行切换')
    args = ap.parse_args()

    # ── design-file 合并 (CLI 参数优先) ──────────────────
    if args.design_file:
        try:
            with open(args.design_file, 'r', encoding='utf-8-sig') as f:
                design = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            print(f'❌ 无法读取设计文件: {e}')
            sys.exit(1)
        if not isinstance(design, dict):
            print('❌ 设计文件必须是 JSON 对象')
            sys.exit(1)
        # 仅当 CLI 未显式给值时才用设计文件 (None = 未给)
        for key in ('prompt', 'negative', 'width', 'height', 'steps', 'cfg',
                    'seed', 'sampler', 'scheduler', 'unet', 'clip', 'vae',
                    'prefix', 'timeout', 'init_image', 'denoise'):
            if getattr(args, key) is None and key in design:
                setattr(args, key, design[key])
    if not isinstance(args.prompt, str) or not args.prompt.strip():
        ap.error('需要非空 --prompt (或 --design-file 内含 prompt 字段)')
    if args.timeout is None:
        args.timeout = 600
    if type(args.timeout) is not int or args.timeout <= 0:
        ap.error('timeout 必须为正整数')
    if args.no_scheduler:
        ap.error('--no-scheduler 已停用：三模型硬互斥下所有提交都必须走调度器')
    if args.denoise is not None and (not args.init_image or
            type(args.denoise) not in (int, float) or not (0.0 < args.denoise <= 1.0)):
        ap.error('denoise 仅支持 img2img，且必须在 (0, 1] 区间')
    if args.init_image is not None:
        if not isinstance(args.init_image, str) or not args.init_image.strip():
            ap.error('init_image 必须是非空文件路径')
        try:
            args.init_image = check_image(args.init_image)
        except ValueError as exc:
            ap.error(str(exc))

    images, code = run_render(lambda: generate(args, build_prompt(args)),
                              scheduled=True,
                              require_ready=args.require_ready,
                              hold_gpu=args.hold_gpu, tracks_submission=True)
    if code:
        return code
    paths = report_image(images)
    if not paths:
        print('❌ ComfyUI 没有返回已保存的图片')
        return 1
    if args.result_file:
        with open(args.result_file, 'w', encoding='utf-8') as f:
            json.dump({'paths': paths}, f, ensure_ascii=False)
    return 0


def generate(args, prompt):
    print(f"\n📝 prompt: {args.prompt[:80]}...")
    print(f"尺寸: {args.width or 1024}x{args.height or 1024}  steps: {args.steps or 20}  cfg: {args.cfg or 2.5}")
    print(f"模型: {args.unet or DEFAULT_UNET}")

    pid = str(uuid.uuid4())
    payload = json.dumps({'prompt': prompt, 'client_id': 'qwen-img-run', 'prompt_id': pid}).encode('utf-8')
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

    # 轮询
    start = time.time()
    while True:
        time.sleep(3)
        try:
            h = get(f'{BASE}/history/{pid}', timeout=30)
        except Exception:
            if time.time() - start > args.timeout:
                print('\n❌ 超时')
                sys.exit(4)
            continue
        if pid not in h:
            if time.time() - start > args.timeout:
                print('\n❌ 超时 (history 无条目)')
                sys.exit(4)
            continue
        entry = h[pid]
        status = entry.get('status', {})
        s = terminal_history_result(h, pid)
        if s == 'success':
            mark_submission_terminal(pid)
            elapsed = int(time.time() - start)
            print(f'\n✅ 生成成功! 耗时 {elapsed}s')
            return find_image(entry)
        elif s == 'error':
            mark_submission_terminal(pid)
            print('\n❌ 生成失败:')
            print(json.dumps(entry.get('status', {}), ensure_ascii=False)[:1500])
            sys.exit(1)
        if time.time() - start > args.timeout:
            print('\n❌ 超时')
            sys.exit(4)


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    sys.exit(main())