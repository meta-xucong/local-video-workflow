import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import qwen_img_run as image
import qwen_pipeline as pipeline


class ImageRecallTests(unittest.TestCase):
    def test_image_is_reported_only_when_transaction_succeeds(self):
        for code in (0, 4, 5, 6):
            with self.subTest(code=code), \
                    patch.object(sys, 'argv', ['image', '--prompt', 'test']), \
                    patch.object(image, 'run_render', return_value=([('a.png', '', 'output')], code)), \
                    patch.object(image, 'report_image', return_value=['a.png']) as report:
                self.assertEqual(image.main(), code)
                self.assertEqual(report.call_count, int(code == 0))


class PipelineGateTests(unittest.TestCase):
    def setUp(self):
        self.design_path = self.temp_path('.json')
        self.image_path = self.temp_path('.png')
        self.addCleanup(Path(str(self.design_path) + '.image-stage.json').unlink, missing_ok=True)
        self.image_path.write_bytes(b'original image')
        self.design = {'prompt': 'video', 'image_stage': {'prompt': 'first frame'}}
        self.write_design()
        self.events = []
        self.image_rc = 0

    def temp_path(self, suffix):
        with tempfile.NamedTemporaryFile(dir=Path(__file__).resolve().parent,
                                         suffix=suffix, delete=False) as f:
            path = Path(f.name)
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def write_design(self):
        self.design_path.write_text(json.dumps(self.design), encoding='utf-8')

    def run_command(self, command):
        if command[1].endswith('qwen_img_run.py'):
            self.events.append('image')
            if not self.image_rc:
                result_file = Path(command[command.index('--result-file') + 1])
                result_file.write_text(json.dumps({'paths': [str(self.image_path)]}), encoding='utf-8')
            return subprocess.CompletedProcess(command, self.image_rc)
        self.events.append('h3')
        if self.design.get('image_stage'):
            self.assertEqual(command[command.index('--first-frame') + 1], str(self.image_path))
        return subprocess.CompletedProcess(command, 0)

    def run_pipeline(self, *flags):
        with patch.object(sys, 'argv', ['qwen_pipeline.py', '--design-file', str(self.design_path), *flags]), \
                patch.object(pipeline.subprocess, 'run', side_effect=self.run_command), \
                contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
            try:
                pipeline.main()
            except SystemExit as error:
                return error.code, output.getvalue()
        return 0, output.getvalue()

    def test_confirmation_required_then_passes_first_frame(self):
        self.assertEqual(self.run_pipeline('--confirm-image')[0], 2)
        self.assertEqual(self.events, [])
        code, output = self.run_pipeline()
        self.assertEqual(code, 0)
        self.assertIn(str(self.image_path), output)
        self.assertEqual(self.run_pipeline()[0], 0)
        self.assertEqual(self.events, ['image'])
        self.assertEqual(self.run_pipeline('--confirm-image')[0], 0)
        self.assertEqual(self.events, ['image', 'h3'])

    def test_changed_design_or_image_requires_new_review(self):
        self.run_pipeline()
        self.design['prompt'] = 'a different video'
        self.write_design()
        self.assertEqual(self.run_pipeline('--confirm-image')[0], 2)
        self.design['prompt'] = 'video'
        self.write_design()
        self.image_path.write_bytes(b'changed image')
        self.assertEqual(self.run_pipeline('--confirm-image')[0], 2)
        self.assertEqual(self.events, ['image'])

    def test_failed_recall_does_not_create_confirmation_record(self):
        self.image_rc = 5
        self.assertEqual(self.run_pipeline()[0], 5)
        self.assertEqual(self.run_pipeline('--confirm-image')[0], 2)
        self.assertEqual(self.events, ['image'])

    def test_direct_video_keeps_single_run(self):
        self.design['image_stage'] = None
        self.write_design()
        self.assertEqual(self.run_pipeline()[0], 0)
        self.assertEqual(self.events, ['h3'])
