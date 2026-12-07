# -*- coding: utf-8 -*-
"""MiniMax H3 技能 2.0 — 设计文件执行器
校验用户定稿的 JSON 设计文件, 通过 vram_scheduler 自动切换显存,
调用 h3_run.py 生成视频, 完成后自动回召 qwen4。

2.0 变化: 不再要求用户手动切 8199 控制台 / DSH 模型选择器。
调度器自动 release → h3_run → recall。
"""
import argparse
import csv
import json
import io
import os
import subprocess
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
H3_RUN = os.path.join(HERE, 'h3_run.py')
VRAM_SCHEDULER = os.path.join(HERE, 'vram_scheduler.py')
COMFY_BASE = 'http://127.0.0.1:8188'
OLLAMA_BASE = 'http://127.0.0.1:11434'


def service_ready(url, endpoint, timeout=4):
    try:
        request = urllib.request.Request(url + endpoint)
        with urllib.request.urlopen(request, timeout=timeout):
            return True
    except Exception:
        return False


def ollama_processes():
    """1.0 兼容: 检查 Ollama 进程 (仅 --no-scheduler 模式使用)"""
    result = subprocess.run(['tasklist', '/FO', 'CSV', '/NH'],
                            capture_output=True, timeout=15, check=True)
    output = result.stdout.decode('utf-8', errors='replace')
    names = {'ollama.exe', 'ollama app.exe', 'llama-server.exe'}
    return [row[0] for row in csv.reader(output.splitlines())
            if row and row[0].lower() in names]


def main():
    if hasattr(sys.stdout, 'buffer'):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8',
                                      errors='replace')
    parser = argparse.ArgumentParser(
        description='Run a finalized design via VRAM scheduler (2.0).')
    parser.add_argument('--design-file', required=True,
                        help='JSON file containing the user-approved prompt')
    parser.add_argument('--timeout', type=int, default=None,
                        help='generation timeout in seconds (default: h3_run.py default)')
    parser.add_argument('--model', default=None,
                        help='H3 diffusion model filename for the UNETLoader node '
                             '(e.g. minimax_h3_ref2va_pruned_int8_convrot.safetensors; '
                             'required when the design uses refs)')
    parser.add_argument('--no-scheduler', action='store_true',
                        help='skip VRAM scheduler (legacy 1.0 mode: assume user '
                             'already switched manually)')
    args = parser.parse_args()

    design_path = os.path.abspath(args.design_file)
    try:
        with open(design_path, 'r', encoding='utf-8-sig') as design_file:
            design = json.load(design_file)
    except (OSError, json.JSONDecodeError) as exc:
        parser.error(f'cannot read finalized design file: {exc}')

    if not isinstance(design, dict) or not isinstance(design.get('prompt'), str) \
            or not design['prompt'].strip():
        parser.error('design file must contain a non-empty string field named prompt')
    prefix = design.get('prefix', 'H3_run')
    if not isinstance(prefix, str) or not prefix.strip():
        parser.error('prefix must be a non-empty string')

    command = [sys.executable, H3_RUN, '--require-ready', '--watch', '--prompt',
               design['prompt'], '--prefix', prefix]
    negative = design.get('negative')
    if negative is not None:
        if not isinstance(negative, str):
            parser.error('negative must be a string')
        if negative.strip():
            command.extend(['--negative', negative.strip()])
    integer_fields = ('seed', 'steps', 'length', 'width', 'height')
    for name in integer_fields:
        value = design.get(name)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, int):
                parser.error(f'{name} must be an integer')
            command.extend(['--' + name.replace('_', '-'), str(value)])
    strength = design.get('lora_strength')
    if strength is not None:
        if isinstance(strength, bool) or not isinstance(strength, (int, float)):
            parser.error('lora_strength must be numeric')
        command.extend(['--lora-strength', str(strength)])
    if isinstance(design.get('seed'), int) and design['seed'] < 0:
        parser.error('seed must be zero or greater')
    if isinstance(design.get('steps'), int) and design['steps'] <= 0:
        parser.error('steps must be positive')
    if isinstance(design.get('length'), int) and design['length'] <= 0:
        parser.error('length must be positive')
    if isinstance(design.get('width'), int) and design['width'] <= 0:
        parser.error('width must be positive')
    if isinstance(design.get('height'), int) and design['height'] <= 0:
        parser.error('height must be positive')
    if isinstance(design.get('lora_strength'), (int, float)) \
            and not 0 <= design['lora_strength'] <= 2:
        parser.error('lora_strength must be between 0 and 2')
    model = design.get('model')
    if model is not None and (not isinstance(model, str) or not model.strip()):
        parser.error('model must be a non-empty string (H3 diffusion model filename)')
    if model is not None:
        command.extend(['--model', model])

    # ---- image fields ----
    # video frame count: length snapped up to the model's 17k+5 grid
    length_value = design.get('length', 124)
    frame_count = length_value
    while frame_count % 17 != 5:
        frame_count += 1

    def image_path(value, field):
        if not isinstance(value, str) or not value.strip():
            parser.error(f'{field} must be a non-empty string path')
        path = os.path.abspath(value)
        if not os.path.isfile(path):
            parser.error(f'{field}: file not found: {path}')
        return path

    first_frame = design.get('first_frame')
    if first_frame is not None:
        command.extend(['--first-frame', image_path(first_frame, 'first_frame')])
    last_frame = design.get('last_frame')
    if last_frame is not None:
        command.extend(['--last-frame', image_path(last_frame, 'last_frame')])

    keyframes = design.get('keyframes')
    if keyframes is not None:
        if not isinstance(keyframes, list):
            parser.error('keyframes must be an array of {path, frame_idx}')
        for i, kf in enumerate(keyframes):
            if not isinstance(kf, dict) or 'path' not in kf or 'frame_idx' not in kf:
                parser.error(f'keyframes[{i}] must be an object with path and frame_idx')
            idx = kf['frame_idx']
            if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
                parser.error(f'keyframes[{i}].frame_idx must be a non-negative integer')
            if idx >= frame_count:
                parser.error(f'keyframes[{i}].frame_idx ({idx}) must be less than the '
                             f'video frame count ({frame_count} for length={length_value})')
            command.extend(['--keyframe',
                            f'{image_path(kf["path"], f"keyframes[{i}].path")}:{idx}'])

    refs = design.get('refs')
    if refs is not None:
        if not isinstance(refs, list):
            parser.error('refs must be an array of image paths')
        if len(refs) > 9:
            parser.error('refs supports at most 9 images')
        for i, ref in enumerate(refs):
            command.extend(['--ref', image_path(ref, f'refs[{i}]')])

    # refs and anchors may be combined: refs go to ReferenceToVideo slots
    # (identity/style/scene), anchors stay on the keyframe channel. Total
    # reference slots = refs + anchor images, capped at 9.
    anchor_count = ((1 if first_frame is not None else 0)
                    + (1 if last_frame is not None else 0)
                    + (len(keyframes) if keyframes else 0))
    if refs and len(refs) + anchor_count > 9:
        parser.error(f'reference slots total 9 (ref_image_0..8): refs {len(refs)} + '
                     f'anchor images {anchor_count} exceeds the cap')
    if refs and model is None:
        parser.error('refs require the "model" field (H3 diffusion model filename, '
                     'e.g. minimax_h3_ref2va_pruned_int8_convrot.safetensors) because '
                     'the ReferenceToVideo path needs the ref2va checkpoint')
    if args.timeout is not None:
        command.extend(['--timeout', str(args.timeout)])

    # ── 2.0: VRAM 调度器自动切换 ──────────────────────
    if not args.no_scheduler:
        # 检查 ComfyUI 是否可达 (调度器需要它)
        comfyui_ready = service_ready(COMFY_BASE, '/system_stats')
        if not comfyui_ready:
            print('❌ ComfyUI 未运行 (8188)。请先启动:')
            print('   schtasks /Run /TN "ComfyUI_H3"')
            sys.exit(2)

        # Step 1: release — 卸载 qwen4, 让出显存
        print('=' * 50)
        print('  VRAM Scheduler: release (卸载 qwen4)')
        print('=' * 50)
        release_result = subprocess.run(
            [sys.executable, VRAM_SCHEDULER, 'release'],
            capture_output=False, timeout=60)
        if release_result.returncode not in (0, 1):
            print(f'⚠️  release 返回 {release_result.returncode}, 继续 ...')
        print()

        # Step 2: 执行 h3_run.py (提交 + 轮询 + 输出)
        print('=' * 50)
        print(f'  执行设计: {design_path}')
        print('=' * 50)
        result = subprocess.run(command)
        gen_rc = result.returncode
        print()

        # Step 3: recall — 回召 qwen4 (无论成功失败都回召)
        print('=' * 50)
        print('  VRAM Scheduler: recall (回召 qwen4)')
        print('=' * 50)
        recall_result = subprocess.run(
            [sys.executable, VRAM_SCHEDULER, 'recall'],
            capture_output=False, timeout=180)
        if recall_result.returncode not in (0, 1):
            print(f'⚠️  recall 返回 {recall_result.returncode}')
        print()

        if gen_rc:
            print(f'❌ 生成失败 (exit {gen_rc}), qwen4 已回召')
            sys.exit(gen_rc)

        print('✅ 生成完成, qwen4 已回召')
        sys.exit(0)

    # ── 1.0 兼容模式: 用户已手动切换 ──────────────────
    else:
        running = ollama_processes()
        ollama_ready = service_ready(OLLAMA_BASE, '/api/version')
        comfyui_ready = service_ready(COMFY_BASE, '/system_stats')
        if running or ollama_ready or not comfyui_ready:
            print('Execution stopped. Confirm Ollama/Qwen is stopped and ComfyUI is ready')
            print('in the 8199 console, select the AISelf model in DSH, then enter 继续.')
            sys.exit(10)

        print(f'Running approved design from {design_path}')
        result = subprocess.run(command)
        if result.returncode:
            sys.exit(result.returncode)


if __name__ == '__main__':
    main()
