# -*- coding: utf-8 -*-
"""MiniMax H3 技能 2.0 — 设计文件执行器
校验用户定稿的 JSON 设计文件, 通过 vram_scheduler 自动切换显存,
调用 h3_run.py 生成视频, 完成后自动回召 qwen4。

2.0 变化: 不再要求用户手动切 8199 控制台 / DSH 模型选择器。
调度器自动 release → h3_run → recall。
"""
import argparse
from contextlib import ExitStack
import csv
import hashlib
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import urllib.request

from qwen_img_run import recall_qwen, release_qwen

HERE = os.path.dirname(os.path.abspath(__file__))
H3_RUN = os.path.join(HERE, 'h3_run.py')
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


def image_digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def run_image_stage(design_path, design, args, parser):
    record_path = Path(design_path + '.image-stage.json')
    design_hash = hashlib.sha256(json.dumps(design, sort_keys=True,
                                            ensure_ascii=False).encode('utf-8')).hexdigest()
    try:
        record = json.loads(record_path.read_text(encoding='utf-8'))
        path = Path(record['path'])
        if (record['design_hash'] != design_hash or not path.is_absolute()
                or image_digest(path) != record['image_hash']):
            path = None
    except (OSError, ValueError, KeyError, TypeError):
        path = None

    if args.confirm_image:
        if path is None:
            parser.error('缺少有效的待确认图片，或设计/图片有变更。请先不带 --confirm-image 运行。')
        print(f'已确认 H3 图片: {path}', flush=True)
        return str(path)

    if path is None:
        with ExitStack() as stack:
            def temp_path():
                with tempfile.NamedTemporaryFile(dir=record_path.parent, suffix='.tmp', delete=False) as f:
                    temp = Path(f.name)
                stack.callback(temp.unlink, missing_ok=True)
                return temp

            stage_design = temp_path()
            result_file = temp_path()
            stage_design.write_text(json.dumps(design['image_stage'], ensure_ascii=False),
                                    encoding='utf-8')
            result = subprocess.run([sys.executable, os.path.join(HERE, 'qwen_img_run.py'),
                                     '--design-file', str(stage_design),
                                     '--result-file', str(result_file)])
            if result.returncode:
                sys.exit(result.returncode)
            try:
                paths = json.loads(result_file.read_text(encoding='utf-8'))['paths']
                if not isinstance(paths, list) or len(paths) != 1:
                    raise ValueError('图片阶段须产出恰好一张图片')
                path = Path(paths[0])
                if not path.is_absolute() or path.suffix.lower() not in ('.png', '.jpg', '.jpeg', '.webp'):
                    raise ValueError('需要可供 H3 使用的本地绝对图片路径')
                record = {'path': str(path), 'design_hash': design_hash,
                          'image_hash': image_digest(path)}
                new_record = temp_path()
                new_record.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
                new_record.replace(record_path)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                parser.error(f'无法保存图片确认记录: {exc}')

    print(f'待确认图片（Qwen4 已回召）: {path}')
    print(f'确认后续跑: python "{os.path.abspath(__file__)}" '
          f'--design-file "{design_path}" --confirm-image')
    return None


def main():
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
    parser.add_argument('--confirm-image', action='store_true',
                        help='continue H3 only after the Qwen-Image stage has completed')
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
    image_stage = design.get('image_stage')
    if image_stage is not None:
        if (not isinstance(image_stage, dict) or not isinstance(image_stage.get('prompt'), str)
                or not image_stage['prompt'].strip()):
            parser.error('image_stage 必须是包含非空 prompt 的对象')
        if args.no_scheduler:
            parser.error('image_stage 需要自动回召，不支持 --no-scheduler')
        if design.get('first_frame') is not None:
            parser.error('image_stage 的产物用作首帧，请将 first_frame 留空')
    elif args.confirm_image:
        parser.error('--confirm-image requires image_stage in the design file')

    prefix = design.get('prefix', 'H3_run')
    if not isinstance(prefix, str) or not prefix.strip():
        parser.error('prefix must be a non-empty string')

    command = [sys.executable, H3_RUN, '--watch', '--prompt',
               design['prompt'], '--prefix', prefix]
    if image_stage is None:
        command.append('--require-ready')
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
    anchor_count = ((1 if first_frame is not None or image_stage is not None else 0)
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

    if image_stage is not None:
        approved_image = run_image_stage(design_path, design, args, parser)
        if approved_image is None:
            return
        command.extend(['--first-frame', approved_image])

    # ── 2.0: VRAM 调度器自动切换 ──────────────────────
    if not args.no_scheduler:
        if image_stage is None and not service_ready(COMFY_BASE, '/system_stats'):
            print('❌ ComfyUI 未运行 (8188)。请先启动:')
            print('   schtasks /Run /TN "ComfyUI_H3"')
            sys.exit(2)
        try:
            if not release_qwen():
                print('❌ Qwen4 release 失败')
                sys.exit(1)
            print(f'执行 H3 设计: {design_path}', flush=True)
            gen_rc = subprocess.run(command).returncode
        finally:
            recalled = recall_qwen()
            if not recalled:
                print('❌ 未确认 Qwen4 已回召，请检查 8199 控制台')
        sys.exit(gen_rc or (0 if recalled else 5))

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
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    main()
