import sys
from pathlib import Path
import unittest

ROOT = Path(r'C:\Users\Administrator\Documents\deepseek-harness\default-workspace\OpenMontage')
sys.path.insert(0, str(ROOT))
from local_gpu_runtime.sulphur_profile import MODEL, REF_MODEL, validate_profile


class SulphurRefProfileTests(unittest.TestCase):
    def test_base_profile_keeps_w4a8(self):
        validate_profile({'profile': 'sulphur3-w4a8', 'model': MODEL, 'refs': []})

    def test_ref_profile_accepts_ref2va(self):
        validate_profile({'profile': 'sulphur3-w4a8', 'model': REF_MODEL,
                          'refs': ['identity.png']})

    def test_ref_profile_rejects_unrelated_model(self):
        with self.assertRaises(ValueError):
            validate_profile({'profile': 'sulphur3-w4a8',
                              'model': 'other.safetensors',
                              'refs': ['identity.png']})
