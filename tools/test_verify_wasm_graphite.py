import json
import tempfile
import unittest
import zipfile
import hashlib
from pathlib import Path
from unittest.mock import patch

import verify_wasm_graphite


class GraphiteVerifierTests(unittest.TestCase):
    def metadata(self, root, **changes):
        value = {"backend": "graphite-webgpu", "patched": True, "gn_args": {
            "skia_enable_graphite": True, "skia_enable_ganesh": False,
            "skia_use_webgpu": True, "skia_use_webgl": False, "skia_use_gl": False},
            "patches": [{"file": "caps.patch", "sha256": hashlib.sha256(b"patch").hexdigest()}]}
        value.update(changes)
        path = root / "metadata.json"
        path.write_text(json.dumps(value))
        return path

    def test_accepts_graphite_symbols_and_rejects_ganesh(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = self.metadata(root)
            archive = root / "slice.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("caps.patch", b"patch")
            with patch.object(verify_wasm_graphite, "symbols", return_value="graphite Dawn webgpu"):
                self.assertEqual(verify_wasm_graphite.verify(archive, metadata), [])
            with patch.object(verify_wasm_graphite, "symbols", return_value="graphite Dawn webgpu GrGL"):
                self.assertTrue(verify_wasm_graphite.verify(archive, metadata))

    def test_metadata_requires_graphite_only_flags(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = self.metadata(root, patched=False)
            archive = root / "slice.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("caps.patch", b"patch")
            with patch.object(verify_wasm_graphite, "symbols", return_value="graphite Dawn webgpu"):
                self.assertTrue(verify_wasm_graphite.verify(archive, metadata))


if __name__ == "__main__":
    unittest.main()
