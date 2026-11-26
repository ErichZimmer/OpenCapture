import hashlib
import tempfile
import unittest
from pathlib import Path

from opencapture.assets import verify_vendor


class AssetManifestTests(unittest.TestCase):
    def test_manifest_detects_changed_missing_and_unlisted_files(self):
        with tempfile.TemporaryDirectory() as directory:
            vendor = Path(directory)
            script = vendor / "modal.js"
            contents = b"export const version = 1;\n"
            script.write_bytes(contents)
            digest = hashlib.sha256(contents).hexdigest()
            (vendor / "manifest.sha256").write_text(f"{digest}  modal.js\n", encoding="utf-8")
            self.assertEqual(verify_vendor(vendor), 1)

            script.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "mismatch"):
                verify_vendor(vendor)

            script.unlink()
            with self.assertRaisesRegex(ValueError, "different files"):
                verify_vendor(vendor)

            script.write_bytes(contents)
            (vendor / "unlisted.js").touch()
            with self.assertRaisesRegex(ValueError, "different files"):
                verify_vendor(vendor)
