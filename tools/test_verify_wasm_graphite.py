import json
import tempfile
import unittest
import zipfile
import hashlib
from pathlib import Path
from unittest.mock import patch

import verify_wasm_graphite
from write_graphite_metadata import effective_graphite_args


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
                bundle.writestr(verify_wasm_graphite.METADATA_PATH, metadata.read_bytes())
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
                bundle.writestr(verify_wasm_graphite.METADATA_PATH, metadata.read_bytes())
            with patch.object(verify_wasm_graphite, "symbols", return_value="graphite Dawn webgpu"):
                self.assertTrue(verify_wasm_graphite.verify(archive, metadata))

    def test_symbol_filter_does_not_reject_triangle_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = self.metadata(root)
            archive = root / "slice.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("caps.patch", b"patch")
                bundle.writestr(verify_wasm_graphite.METADATA_PATH, metadata.read_bytes())
            with patch.object(verify_wasm_graphite, "symbols",
                              return_value="graphite Dawn webgpu drawTriangles"):
                self.assertEqual(verify_wasm_graphite.verify(archive, metadata), [])

    def test_metadata_requires_effective_graphite_gn_configuration(self):
        text = """For wasm32:\n        skia_enable_graphite = true\n        skia_enable_ganesh = false\n        skia_use_dawn = true\n        skia_use_webgpu = true\n        skia_use_webgl = false\n        skia_use_gl = false\n        skia_use_vulkan = false\n        target_os = \"wasm\"\n        target_cpu = \"wasm\"\n"""
        self.assertEqual(effective_graphite_args(text)["target_cpu"], "wasm")
        with self.assertRaisesRegex(ValueError, "skia_use_gl"):
            effective_graphite_args(text.replace("skia_use_gl = false", "skia_use_gl = true"))

    def test_archive_requires_packaged_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = self.metadata(root)
            archive = root / "slice.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("caps.patch", b"patch")
            with patch.object(verify_wasm_graphite, "symbols",
                              return_value="graphite Dawn webgpu"):
                problems = verify_wasm_graphite.verify(archive, metadata)
            self.assertTrue(any("packaged metadata" in problem for problem in problems))

    def test_symbol_extraction_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "slice.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("../../outside.a", b"not an archive")
            with self.assertRaisesRegex(ValueError, "escapes extraction root"):
                verify_wasm_graphite.symbols(archive)


if __name__ == "__main__":
    unittest.main()
