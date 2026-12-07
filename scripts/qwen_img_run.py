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
  python qwen_img_run.py --prompt "..." --no-scheduler   # 跳过 VRAM 调度 (手动已切)
  python qwen_img_run.py --prompt "..." --require-ready  # 服务未就绪直接退出

设计文件字段 (JSON, 均可选, CLI 同名参数优先):
  prompt / negative / width / height / steps / cfg / seed /
  sampler / scheduler / unet / clip / vae / prefix / timeout

环境变量:
  COMFYUI_URL   http://127.0.0.1:8188
  OLLAMA_URL    http://127.0.0.1:11434  (调度器用)

退出码: 0 成功 / 1 提交失败 / 2 服务未就绪 / 3 服务崩溃 / 4 超时
"""
import argparse
import io
import json
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error

# ── stdout 编码修复 ────────────────────────────────────
if hasattr(sys.stdout, 'buffer'):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
if hasattr(sys.stderr, 'buffer'):
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

BASE = os.environ.get('COMFYUI_URL', 'http://127.0.0.1:8188')
SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WF_PATH = os.path.join(SKILL_DIR, 'assets', 'QwenImage_workflow.json')
TASK_NAME = 'ComfyUI_H3'
OUTPUT_DIR = r'D:/Comfy-Desktop/ComfyUI-Installs/ComfyUI (1)/ComfyUI/output'
VRAM_SCHEDULER = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'vram_scheduler.py')

# 默认模型/CLIP/VAE (与 QwenImage_workflow.json 一致)
DEFAULT_UNET = 'qwen_image_2.1_int8_convrot.safetensors'
DEFAULT_CLIP = 'qwen3vl_8b_int8_convrot.safetensors'
DEFAULT_VAE = 'qwen_image_2.1_vae_bf16.safetensors'
DEFAULT_NEG = 'blurry, low quality, worst quality, jpeg artifacts, watermark, text, signature'


def get(url, timeout=15):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def post(url, payload, timeout=30):
    data = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(url, data=data, headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def service_ready():
    try:
        get(f'{BASE}/system_stats', timeout=4)
        return True
    except Exception:
        return False


def ensure_service():
    if service_ready():
        return
    print('ComfyUI 未运行，通过计划任务启动...')
    subprocess.run(['schtasks', '/Run', '/TN', TASK_NAME], capture_output=True, timeout=15)
    for i in range(60):
        time.sleep(3)
        if service_ready():
            print(f'✅ ComfyUI 就绪 ({(i+1)*3}s)')
            return
    print('❌ ComfyUI 启动超时（180s）')
    sys.exit(2)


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
    for fn, sub, typ in fi:
        print(f'\n🖼️  {fn}')
        print(f'   本地: {OUTPUT_DIR}/{sub}/{fn}'.replace('//', '/'))
        print(f'   在线: {BASE}/view?filename={urllib.request.quote(fn)}'
              f'&subfolder={urllib.request.quote(sub)}&type={typ}')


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
    # EmptySD3LatentImage
    if args.width:
        prompt['12']['inputs']['width'] = args.width
    if args.height:
        prompt['12']['inputs']['height'] = args.height
    # CLIPTextEncode positive
    prompt['6']['inputs']['prompt'] = args.prompt
    # CLIPTextEncode negative
    prompt['7']['inputs']['prompt'] = args.negative or DEFAULT_NEG
    # SaveImage prefix
    prompt['9']['inputs']['filename_prefix'] = args.prefix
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
    ap.add_argument('--prefix', default='QwenImg', help='输出文件名前缀')
    ap.add_argument('--timeout', type=int, default=600, help='轮询超时秒数 (默认 600)')
    ap.add_argument('--require-ready', action='store_true', help='服务未就绪直接退出')
    ap.add_argument('--no-scheduler', action='store_true', help='跳过 VRAM 调度器')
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
                    'prefix', 'timeout'):
            if getattr(args, key) is None and key in design:
                setattr(args, key, design[key])
    if not args.prompt:
        ap.error('需要 --prompt (或 --design-file 内含 prompt 字段)')

    # 服务检查
    if args.require_ready:
        if not service_ready():
            print('❌ ComfyUI 尚未就绪')
            sys.exit(2)
    else:
        ensure_service()

    # VRAM 调度: release qwen4 -> 生成 -> recall
    if not args.no_scheduler and os.path.isfile(VRAM_SCHEDULER):
        print('🔄 VRAM 调度: 卸载 qwen4 ...')
        subprocess.run([sys.executable, VRAM_SCHEDULER, 'release'],
                       capture_output=True, timeout=60)

    # 构建并提交
    prompt = build_prompt(args)
    print(f"\n📝 prompt: {args.prompt[:80]}...")
    print(f"尺寸: {args.width or 1024}x{args.height or 1024}  steps: {args.steps or 20}  cfg: {args.cfg or 2.5}")
    print(f"模型: {args.unet or DEFAULT_UNET}")

    payload = json.dumps({'prompt': prompt, 'client_id': 'qwen-img-run'}).encode('utf-8')
    req = urllib.request.Request(f'{BASE}/prompt', data=payload,
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        print(f'\n❌ HTTP {e.code}:')
        print(e.read().decode('utf-8', errors='replace')[:1500])
        sys.exit(1)
    if 'prompt_id' not in result:
        print('❌ 提交失败:', json.dumps(result, ensure_ascii=False)[:800])
        sys.exit(1)
    pid = result['prompt_id']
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
        s = entry.get('status', {}).get('status_str', '')
        if s == 'success':
            elapsed = int(time.time() - start)
            print(f'\n✅ 生成成功! 耗时 {elapsed}s')
            report_image(find_image(entry))
            # recall qwen4
            if not args.no_scheduler and os.path.isfile(VRAM_SCHEDULER):
                print('\n🔄 VRAM 调度: 回召 qwen4 ...')
                subprocess.run([sys.executable, VRAM_SCHEDULER, 'recall'],
                               capture_output=True, timeout=120)
            sys.exit(0)
        elif s == 'error':
            print('\n❌ 生成失败:')
            print(json.dumps(entry.get('status', {}), ensure_ascii=False)[:1500])
            sys.exit(1)
        if time.time() - start > args.timeout:
            print('\n❌ 超时')
            sys.exit(4)


if __name__ == '__main__':
    main()