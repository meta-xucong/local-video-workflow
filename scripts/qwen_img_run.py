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

退出码: 0 成功 / 1 生成失败 / 2 服务未就绪 / 4 超时 / 5 未确认 Qwen4 回召
"""
import argparse
from urllib.parse import quote
import json
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error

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
        body = r.read()
        return json.loads(body) if body else {}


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


def recall_qwen():
    # ComfyUI retains models after a job. Free them only when its queue is idle.
    try:
        queue = get(f'{BASE}/queue', timeout=5)
        if queue.get('queue_running') == [] and queue.get('queue_pending') == []:
            post(f'{BASE}/free', {'unload_models': True, 'free_memory': True}, timeout=5)
    except Exception as exc:
        print(f'⚠️ ComfyUI 显存清理异常: {exc}')
    if os.path.isfile(VRAM_SCHEDULER):
        print('\n🔄 VRAM 调度: 回召 qwen4 ...')
        try:
            result = subprocess.run([sys.executable, VRAM_SCHEDULER, 'recall'],
                                    capture_output=True, timeout=260)
            if result.returncode:
                print(f'⚠️ qwen4 recall 返回 {result.returncode}')
            for output in (result.stdout, result.stderr):
                if output:
                    print(output.decode('utf-8', errors='replace'))
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError) as exc:
            print(f'⚠️ qwen4 recall 异常: {exc}')
    return False


def release_qwen():
    print('🔄 VRAM 调度: 卸载 qwen4 ...')
    try:
        result = subprocess.run([sys.executable, VRAM_SCHEDULER, 'release'], timeout=75)
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        print(f'❌ qwen4 release 异常: {exc}')
        return False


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
    ap.add_argument('--no-scheduler', action='store_true', help='跳过 VRAM 调度器')
    ap.add_argument('--result-file', default=None, help='成功后写入图片路径的 JSON 文件')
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
    if not isinstance(args.prompt, str) or not args.prompt.strip():
        ap.error('需要非空 --prompt (或 --design-file 内含 prompt 字段)')
    if args.timeout is None:
        args.timeout = 600
    if type(args.timeout) is not int or args.timeout <= 0:
        ap.error('timeout 必须为正整数')

    # 服务检查
    if args.require_ready and not service_ready():
        print('❌ ComfyUI 尚未就绪')
        return 2

    scheduled = not args.no_scheduler
    if scheduled and not os.path.isfile(VRAM_SCHEDULER):
        print('❌ 找不到 VRAM 调度器')
        return 1
    prompt = build_prompt(args)
    try:
        if scheduled and not release_qwen():
            print('❌ Qwen4 release 失败')
            return 1
        if not args.require_ready:
            ensure_service()
        images = generate(args, prompt)
    finally:
        recalled = not scheduled or recall_qwen()
        if not recalled:
            print('❌ 未确认 Qwen4 已回召，请检查 8199 控制台')

    paths = report_image(images)
    if not recalled:
        return 5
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
            return find_image(entry)
        elif s == 'error':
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