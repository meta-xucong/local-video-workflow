"""Regression tests for h3_run.apply_images first/last-frame injection.

2026-12-28 sulphur3-closeup-test 复盘: the Sulphur-3 workflow template leaves
MiniMaxH3ImageToVideo.first_frame unlinked (link=null), so apply_images used to
route the anchor image only through the MiniMaxH3AddGuide conditioning chain —
a weak guide the model can ignore, which let it re-establish a wide shot
mid-segment and re-invent the face. The fix connects first_frame/last_frame
directly into ImageToVideo's geometry-anchor inputs as well.
"""
import sys
import types
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import h3_run


OBJ_INFO = {
    'MiniMaxH3ImageToVideo': {'input': {'required': {}, 'optional': {}}},
    'MiniMaxH3ReferenceToVideo': {'input': {'required': {}, 'optional': {
        'ref_images.ref_image_0': [None], 'ref_images.ref_image_1': [None]}}},
}


def base_prompt():
    """Minimal Sulphur-like API prompt: ImageToVideo(21) -> BasicGuider(23)."""
    return {
        '21': {'class_type': 'MiniMaxH3ImageToVideo', 'inputs': {
            'clip': ['2', 0], 'vae': ['4', 0], 'prompt': 'test',
            'width': 736, 'height': 960, 'length': 192}},
        '23': {'class_type': 'BasicGuider', 'inputs': {
            'model': ['18', 0], 'conditioning': ['21', 0]}},
    }


def make_args(**overrides):
    defaults = dict(first_frame=None, last_frame=None, keyframe=[], ref=[], model=None)
    defaults.update(overrides)
    return types.SimpleNamespace(**defaults)


class AnchorTests(unittest.TestCase):
    def setUp(self):
        self.frame = Path(__file__).resolve().parent / '_anchor_frame.png'
        self.frame.write_bytes(b'\x89PNG\r\n\x1a\n' + b'\x00' * 32)
        self.addCleanup(self.frame.unlink, missing_ok=True)
        self._upload = h3_run.upload_image
        h3_run.upload_image = lambda path: Path(path).name
        self.addCleanup(setattr, h3_run, 'upload_image', self._upload)

    def test_first_frame_connects_geometry_anchor_and_addguide(self):
        prompt = base_prompt()
        h3_run.apply_images(prompt, make_args(first_frame=str(self.frame)), OBJ_INFO)
        anchor = prompt['21']['inputs'].get('first_frame')
        self.assertIsInstance(anchor, list, 'first_frame must link into ImageToVideo')
        self.assertEqual(anchor[1], 0)
        self.assertEqual(prompt[anchor[0]]['class_type'], 'LoadImage')
        guides = [d for d in prompt.values() if d['class_type'] == 'MiniMaxH3AddGuide']
        self.assertEqual(len(guides), 1, 'AddGuide chain must still be built')
        self.assertEqual(guides[0]['inputs']['frame_idx'], 0)
        self.assertEqual(prompt['23']['inputs']['conditioning'], [guides[0].__class__ and
                         next(nid for nid, d in prompt.items() if d is guides[0]), 0])

    def test_last_frame_connects_geometry_anchor(self):
        prompt = base_prompt()
        h3_run.apply_images(prompt, make_args(first_frame=str(self.frame),
                                              last_frame=str(self.frame)), OBJ_INFO)
        self.assertIn('first_frame', prompt['21']['inputs'])
        self.assertIn('last_frame', prompt['21']['inputs'])
        self.assertIsInstance(prompt['21']['inputs']['last_frame'], list)

    def test_ref_mode_deletes_image_to_video_and_skips_geometry_anchor(self):
        prompt = base_prompt()
        h3_run.apply_images(prompt, make_args(first_frame=str(self.frame),
                                              ref=[str(self.frame)]), OBJ_INFO)
        self.assertFalse(any(d['class_type'] == 'MiniMaxH3ImageToVideo'
                             for d in prompt.values()),
                         'ImageToVideo must be replaced by ReferenceToVideo in ref mode')
        refs = [d for d in prompt.values() if d['class_type'] == 'MiniMaxH3ReferenceToVideo']
        self.assertEqual(len(refs), 1)
        self.assertIn('ref_images.ref_image_0', refs[0]['inputs'])

    def test_no_images_is_noop(self):
        prompt = base_prompt()
        h3_run.apply_images(prompt, make_args(), OBJ_INFO)
        self.assertEqual(prompt, base_prompt())

    def test_keyframe_only_does_not_touch_geometry_anchor(self):
        prompt = base_prompt()
        h3_run.apply_images(prompt, make_args(keyframe=[(str(self.frame), 96)]), OBJ_INFO)
        self.assertNotIn('first_frame', prompt['21']['inputs'],
                         'keyframes ride AddGuide only; no geometry anchor')
        guides = [d for d in prompt.values() if d['class_type'] == 'MiniMaxH3AddGuide']
        self.assertEqual(guides[0]['inputs']['frame_idx'], 96)


if __name__ == '__main__':
    unittest.main()