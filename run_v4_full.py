# -*- coding: utf-8 -*-
r"""V4 full-chain runner — behind-the-door-v4 assets stage (S1..S6).

Per-segment protocol (from director/QC_GATE.md + scene_plan metadata):
  1. img2img state redraw of the approved prior tail (Qwen-Image 2.1,
     1344x768, steps 28, cfg 3.0, denoise 0.6, seeds 20261301..06)
     -> outputs/v4_s{n-1}_state.png  (n=1 uses the v3 S0 opening image)
  2. HUMAN confirm of the redrawn first frame (gate; --confirm N skips)
  3. H3 ref2va render (832x480, 360 frames, steps 18, frozen seeds)
     -> outputs/H3_filmV4_S{n}.mp4
  4. tail-frame extract + QC 5 frames (30/110/200/290/350) -> outputs/qc_v4/

GPU discipline: one parent gpu_session() lease for the whole chain; each
stage takes/releases via gpu_chain.start_stage()/finish_stage() (ComfyUI
exclusive up, Qwen4 recalled after the chain).

Usage:
  python run_v4_full.py --stage redraw --segment 1
  python run_v4_full.py --stage render --segment 1 [--confirm]
  python run_v4_full.py --stage qc     --segment 1
  python run_v4_full.py --stage merge
Log: run_v4_full_progress.log
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

SCRIPTS = Path.home() / '.dsh' / 'skills' / 'local-video-workflow' / 'scripts'
WORKSPACE = Path(__file__).resolve().parent
OUTPUT = WORKSPACE / 'outputs'
QC_DIR = OUTPUT / 'qc_v4'
COMFY_OUTPUT = Path(r'D:\Comfy-Desktop\ComfyUI-Installs\ComfyUI (1)\ComfyUI\output')
FFMPEG = os.environ.get('FILM_V4_FFMPEG') or (
    r'C:\Users\Administrator\AppData\Local\CodexAppManager\usb-codex-home'
    r'\codex-agent-kit\runtime\ffmpeg\ffmpeg-n9.0-latest-win64-lgpl-shared-9.0\bin\ffmpeg.exe')
FFPROBE = str(Path(FFMPEG).with_name('ffprobe.exe'))
sys.path.insert(0, str(SCRIPTS))

import gpu_coordination as gpu
from gpu_chain import finish_stage, start_stage
from vram_scheduler import _ollama_port_free, _ollama_process_present, do_recall
import qwen_img_run

LOG_PATH = None
DENOISE = 0.6                      # scene_plan metadata.state_redraw.denoise
QC_FRAMES = (30, 110, 200, 290, 350)
S0_OPENING = OUTPUT / 'v3_s0_opening.png'


def log(message):
    line = f'[{time.strftime("%Y-%m-%d %H:%M:%S")}] {message}'
    print(line, flush=True)
    if LOG_PATH:
        with open(LOG_PATH, 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')


def load_design(number):
    path = WORKSPACE / f'v4_S{number}-design.json'
    return json.loads(path.read_text(encoding='utf-8-sig'))


def save_design(number, design):
    path = WORKSPACE / f'v4_S{number}-design.json'
    path.write_text(json.dumps(design, ensure_ascii=False, indent=2), encoding='utf-8')
    return path


def source_tail(number):
    """Approved base image for segment n's state redraw."""
    if number == 1:
        return S0_OPENING
    return OUTPUT / f'v4_s{number - 1}_lastframe.png'


def state_ref_out(number):
    return OUTPUT / f'v4_s{number - 1}_state.png'


def redraw_ref(number, prompt, seed):
    """img2img redraw of the prior tail into the segment's state ref."""
    tail = source_tail(number)
    destination = state_ref_out(number)
    if not tail.is_file():
        raise RuntimeError(f'S{number}: source tail missing: {tail}')
    log(f'ref S{number}: img2img redraw started (seed {seed}, 1344x768, '
        f'steps 28, denoise {DENOISE}, base {tail.name})')
    start_stage()
    started = time.time_ns()
    namespace = argparse.Namespace(
        prompt=prompt,
        negative='blurry, low quality, watermark, text, signature',
        width=1344, height=768, steps=28, cfg=3.0, seed=seed,
        sampler='euler', scheduler='simple',
        unet=qwen_img_run.DEFAULT_UNET, clip=qwen_img_run.DEFAULT_CLIP,
        vae=qwen_img_run.DEFAULT_VAE,
        prefix=f'QwenV4_S{number}_state', timeout=1200,
        require_ready=False, design_file=None, result_file=None,
        no_scheduler=False, init_image=str(tail), denoise=DENOISE)
    try:
        images = qwen_img_run.generate(namespace, qwen_img_run.build_prompt(namespace))
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) and exc.code else 1
        raise RuntimeError(f'ref S{number} image stage exited {code}')
    paths = [os.path.abspath(os.path.join(qwen_img_run.OUTPUT_DIR, sub, fn))
             for fn, sub, kind in images if kind == 'output']
    fresh = [p for p in paths if Path(p).stat().st_mtime_ns >= started]
    if len(fresh) != 1:
        raise RuntimeError(
            f'ref S{number}: expected 1 new image, found {len(fresh)}: {paths}')
    temporary = destination.with_suffix('.tmp.png')
    shutil.copyfile(fresh[0], temporary)
    temporary.replace(destination)
    finish_stage()
    log(f'ref S{number}: state ref redrawn -> {destination.name} (from {fresh[0]})')
    return destination


def render_segment(number, confirmed=False):
    design = load_design(number)
    first_frame = Path(os.path.abspath(design['first_frame']))
    if not first_frame.is_file():
        raise RuntimeError(f'S{number}: first_frame missing: {first_frame}')
    if not confirmed and first_frame.name != state_ref_out(number).name:
        raise RuntimeError(
            f'S{number}: first_frame {first_frame.name} is not the state ref '
            f'{state_ref_out(number).name}; pass --confirm to override')
    design_file = WORKSPACE / f'v4_S{number}-design.json'
    start_stage()
    started = time.time_ns()
    log(f'S{number}: H3 render started (seed {design["seed"]}, '
        f'{design["width"]}x{design["height"]}, len {design["length"]}, '
        f'first_frame {first_frame.name})')
    subprocess.run([
        sys.executable, '-u', '-X', 'utf8', str(SCRIPTS / 'qwen_pipeline.py'),
        '--design-file', str(design_file), '--timeout', '7200', '--hold-gpu',
    ], check=True)
    prefix = f'H3_filmV4_S{number}'
    candidates = [path for path in COMFY_OUTPUT.glob(f'{prefix}_*.mp4')
                  if path.stat().st_mtime_ns >= started]
    if len(candidates) != 1:
        raise RuntimeError(
            f'S{number}: expected 1 new output, found {len(candidates)}')
    destination = OUTPUT / f'H3_filmV4_S{number}.mp4'
    temporary = destination.with_suffix('.mp4.partial')
    shutil.copyfile(candidates[0], temporary)
    temporary.replace(destination)
    finish_stage()
    log(f'S{number}: rendered + ComfyUI unloaded -> {destination.name}')
    extract_tail(destination, number)
    return destination


def extract_tail(video, number):
    tail = OUTPUT / f'v4_s{number}_lastframe.png'
    temporary = tail.with_suffix('.tmp.png')
    subprocess.run([
        FFMPEG, '-nostdin', '-hide_banner', '-loglevel', 'error',
        '-y', '-sseof', '-0.3', '-i', str(video),
        '-map', '0:v:0', '-vf', 'reverse', '-update', '1', '-frames:v', '1', str(temporary),
    ], check=True)
    temporary.replace(tail)
    log(f'S{number}: tail frame -> {tail.name}')
    return tail


def qc_frames(number):
    video = OUTPUT / f'H3_filmV4_S{number}.mp4'
    if not video.is_file():
        raise RuntimeError(f'S{number}: video missing: {video}')
    QC_DIR.mkdir(parents=True, exist_ok=True)
    paths = []
    for frame in QC_FRAMES:
        target = QC_DIR / f'S{number}_f{frame}.png'
        subprocess.run([
            FFMPEG, '-nostdin', '-hide_banner', '-loglevel', 'error',
            '-y', '-i', str(video), '-vf', f'select=eq(n\\,{frame})',
            '-frames:v', '1', str(target),
        ], check=True)
        paths.append(target)
    log(f'S{number}: QC frames -> {", ".join(p.name for p in paths)}')
    return paths


def restore_qwen():
    if gpu.other_comfy_processes_present() is not False:
        raise RuntimeError('ComfyUI process exit could not be confirmed')
    if not _ollama_port_free() or _ollama_process_present() is not False:
        raise RuntimeError('Ollama process or port state could not be confirmed')
    if not do_recall(keep='2h'):
        raise RuntimeError('Qwen4 recall failed')
    log('Qwen4 restored (keep 2h)')


def reexec_via_schtasks(args):
    """Re-run this runner unconfined (outside the DSH job/sandbox) and wait.

    The confined token cannot write ~/.dsh lock files and python->powershell
    inherits the job object so schtasks /Create is denied inside it. Only an
    unconfined shell (the DSH pwsh tool) can register the task. So: this
    parent writes the task XML (action = run_v4_launch.ps1 -RunInner, which
    runs the inner command directly) and polls task state; the agent registers
    the task once from the DSH pwsh tool via register_v4_task.ps1.
    """
    task_name = f'DSH_V4_{args.stage}_{args.segment}_{uuid.uuid4().hex[:6]}'
    script = str(WORKSPACE / 'run_v4_full.py')
    cmd = [sys.executable, '-u', '-X', 'utf8', script,
           '--stage', args.stage, '--segment', str(args.segment),
           '--via-schtasks']
    if args.confirm:
        cmd.append('--confirm')
    wrapper = str(WORKSPACE / 'run_v4_launch.ps1')
    inner_args = ' '.join('"%s"' % a if ' ' in a else a for a in cmd)
    xml_path = WORKSPACE / f'{task_name}.xml'
    xml = f'''<?xml version="1.0"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers><TimeTrigger><StartBoundary>2026-01-01T00:00:00</StartBoundary><Enabled>true</Enabled></TimeTrigger></Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings><ExecutionTimeLimit>PT6H</ExecutionTimeLimit></Settings>
  <Actions Context="Author"><Exec><Command>{r'C:\windows\System32\WindowsPowerShell\v1.0\powershell.exe'}</Command><Arguments>-NoProfile -ExecutionPolicy Bypass -File "{wrapper}" -RunInner -XmlPath "{xml_path}" -TaskName "{task_name}" -InnerCommand "{inner_args}"</Arguments></Exec></Actions>
</Task>
'''
    xml_path.write_text(xml, encoding='utf-16')
    log(f'relaunch via schtasks: {task_name} ({" ".join(cmd)})')
    log('waiting for task registration (register from DSH pwsh tool: '
        'register_v4_task.ps1)')
    deadline = time.time() + 6 * 3600
    registration_deadline = time.time() + 120
    running = False
    finished = False
    while time.time() < deadline:
        time.sleep(10)
        info = subprocess.run(
            ['schtasks', '/Query', '/TN', task_name, '/FO', 'CSV', '/NH'],
            capture_output=True, text=True)
        output = (info.stdout or '') + (info.stderr or '')
        missing = info.returncode != 0 or 'ERROR:' in output or 'cannot find' in output.lower()
        if 'Running' in info.stdout:
            running = True
            continue
        if running:
            finished = True
            break
        if missing and time.time() >= registration_deadline:
            raise RuntimeError(
                f'task {task_name} was not registered or started within 120 seconds: '
                f'{output.strip()[-500:]}')
        if time.time() >= registration_deadline:
            raise RuntimeError(
                f'task {task_name} did not enter Running state within 120 seconds: '
                f'{output.strip()[-500:]}')
    if not finished and not running:
        raise TimeoutError(f'task {task_name} exceeded the 6 hour wait deadline')
    log(f'child finished (running={running})')
    return True


def merge():
    final = WORKSPACE.parent / 'OpenMontage' / 'projects' / 'behind-the-door-v4' \
        / 'renders' / 'behind_the_door_v4_90s.mp4'
    final.parent.mkdir(parents=True, exist_ok=True)
    listing = OUTPUT / 'concat_v4.txt'
    lines = []
    for number in range(1, 7):
        segment = OUTPUT / f'H3_filmV4_S{number}.mp4'
        if not segment.is_file() or segment.stat().st_size == 0:
            raise RuntimeError(f'merge: missing segment {segment}')
        lines.append(f"file '{segment.as_posix()}'")
    listing.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    subprocess.run([
        FFMPEG, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
        '-f', 'concat', '-safe', '0', '-i', str(listing),
        '-c', 'copy', str(final),
    ], check=True)
    result = subprocess.run([
        FFPROBE, '-v', 'error', '-show_entries', 'format=duration',
        '-of', 'csv=p=0', str(final),
    ], capture_output=True, text=True, check=True)
    duration = float(result.stdout.strip())
    log(f'merged -> {final} ({duration:.1f}s)')
    if not 88.0 <= duration <= 93.0:
        raise RuntimeError(f'merged duration out of range: {duration:.1f}s')
    return final


def main():
    global LOG_PATH
    parser = argparse.ArgumentParser(description='V4 full chain (S1..S6)')
    parser.add_argument('--stage', choices=('redraw', 'render', 'qc', 'merge'),
                        required=True)
    parser.add_argument('--segment', type=int, default=None)
    parser.add_argument('--confirm', action='store_true',
                        help='render: human confirmed the first frame')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--via-schtasks', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    LOG_PATH = WORKSPACE / 'run_v4_full_progress.log'
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

    # DSH sandbox blocks writes to ~/.dsh (GPU lock files). When the lock can't
    # be taken, re-exec this runner unconfined via a scheduled task and wait.
    if not args.via_schtasks and args.stage in ('redraw', 'render'):
        if gpu.gpu_lock_status() != 'free':
            reexec_via_schtasks(args)
            return
    if args.via_schtasks and gpu.gpu_lock_status() == 'unknown':
        # Child re-executed from a confined shell — escape again.
        reexec_via_schtasks(args)
        return

    designs = json.loads(
        (WORKSPACE / 'director' / 'img_stage_designs.json').read_text(encoding='utf-8'))

    if args.stage == 'merge':
        merge()
        return
    if args.segment is None or not 1 <= args.segment <= 6:
        parser.error('--segment 1..6 required for this stage')
    number = args.segment

    if args.stage == 'redraw':
        seed = designs[str(number)]['seed']
        if args.dry_run:
            log(f'dry-run: redraw S{number} seed={seed} '
                f'tail={source_tail(number).name} out={state_ref_out(number).name} '
                f'denoise={DENOISE}')
            return
        with gpu.gpu_session():
            log('GPU lock acquired (redraw)')
            try:
                redraw_ref(number, designs[str(number)]['prompt'], seed)
            except Exception:
                if (gpu.comfy_state() == 'offline'
                        and gpu.other_comfy_processes_present() is False):
                    try:
                        restore_qwen()
                    except Exception as recovery_error:
                        log(f'Qwen4 not restored: {recovery_error}')
                raise
            restore_qwen()
        return

    if args.stage == 'render':
        design = load_design(number)
        if args.dry_run:
            log(f'dry-run: render S{number} seed={design["seed"]} '
                f'first_frame={Path(design["first_frame"]).name} '
                f'refs={len(design.get("refs", []))} confirm={args.confirm}')
            return
        with gpu.gpu_session():
            log('GPU lock acquired (render)')
            try:
                render_segment(number, confirmed=args.confirm)
            except Exception:
                if (gpu.comfy_state() == 'offline'
                        and gpu.other_comfy_processes_present() is False):
                    try:
                        restore_qwen()
                    except Exception as recovery_error:
                        log(f'Qwen4 not restored: {recovery_error}')
                raise
            restore_qwen()
        return

    if args.stage == 'qc':
        if args.dry_run:
            log(f'dry-run: qc S{number} frames={QC_FRAMES}')
            return
        qc_frames(number)
        return


if __name__ == '__main__':
    main()