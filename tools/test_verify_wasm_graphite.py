import json
import tempfile
import unittest
import zipfile
import hashlib
from pathlib import Path
from unittest.mock import patch

import verify_wasm_graphite
from write_graphite_metadata import effective_graphite_args


GRAPHITE_SYMBOLS = (
    "00000001 T skgpu::graphite::ContextFactory::MakeDawn("
    "skgpu::graphite::DawnBackendContext const&, skgpu::graphite::ContextOptions const&)\n"
    "         U wgpuDeviceCreateBuffer\n"
)


class GraphiteVerifierTests(unittest.TestCase):
    def metadata(self, root, **changes):
        value = {"backend": "graphite-webgpu", "patched": True, "gn_args": {
            "skia_enable_graphite": True, "skia_enable_ganesh": False,
            "skia_use_webgpu": True, "skia_use_webgl": False, "skia_use_gl": False},
            "patches": [{"file": name, "sha256": hashlib.sha256(b"patch").hexdigest()}
                        for name in verify_wasm_graphite.PATCHES]}
        value.update(changes)
        path = root / "metadata.json"
        path.write_text(json.dumps(value))
        return path

    def add_patches(self, bundle):
        for name in verify_wasm_graphite.PATCHES:
            bundle.writestr(name, b"patch")

    def test_metadata_must_name_every_patch_once_and_in_order(self):
        first, second = ({"file": name, "sha256": hashlib.sha256(b"patch").hexdigest()}
                         for name in verify_wasm_graphite.PATCHES)
        for patches, accepted in (([first, second], True), ([first], False), ([second], False), ([], False),
                                  ([second, first], False), ([first, second, second], False)):
            with self.subTest(patches=[entry["file"] for entry in patches]), \
                    tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                metadata = self.metadata(root, patches=patches)
                archive = root / "slice.zip"
                with zipfile.ZipFile(archive, "w") as bundle:
                    self.add_patches(bundle)
                    bundle.writestr(verify_wasm_graphite.METADATA_PATH, metadata.read_bytes())
                with patch.object(verify_wasm_graphite, "symbols", return_value=GRAPHITE_SYMBOLS):
                    problems = verify_wasm_graphite.verify(archive, metadata)
                self.assertEqual([] if accepted else [
                    "metadata must name exactly these Skia patches, in order: "
                    + ", ".join(verify_wasm_graphite.PATCHES)], problems)

    def test_accepts_graphite_symbols_and_rejects_ganesh(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = self.metadata(root)
            archive = root / "slice.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                self.add_patches(bundle)
                bundle.writestr(verify_wasm_graphite.METADATA_PATH, metadata.read_bytes())
            common_api = (
                "000000b8 T SkImage::readPixels(GrDirectContext*, SkImageInfo const&, "
                "void*, unsigned long, int, int, SkImage::CachingHint) const"
            )
            with patch.object(verify_wasm_graphite, "symbols", return_value=GRAPHITE_SYMBOLS + common_api):
                self.assertEqual(verify_wasm_graphite.verify(archive, metadata), [])
            for label, symbol in (("GrDirectContext", "GrDirectContext::flushAndSubmit()"),
                                  ("GrGL", "GrGLGpu::make()")):
                listing = GRAPHITE_SYMBOLS + f"00000001 T {symbol}"
                with self.subTest(symbol=symbol), patch.object(verify_wasm_graphite, "symbols", return_value=listing):
                    problems = verify_wasm_graphite.verify(archive, metadata)
                    self.assertIn(f"forbidden Ganesh/GL symbols: {label}", problems)
            without_import = GRAPHITE_SYMBOLS.splitlines()[0]
            with patch.object(verify_wasm_graphite, "symbols", return_value=without_import):
                problems = verify_wasm_graphite.verify(archive, metadata)
                self.assertIn("missing required symbols: webgpu", problems)

    def test_metadata_requires_graphite_only_flags(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = self.metadata(root, patched=False)
            archive = root / "slice.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                self.add_patches(bundle)
                bundle.writestr(verify_wasm_graphite.METADATA_PATH, metadata.read_bytes())
            with patch.object(verify_wasm_graphite, "symbols", return_value=GRAPHITE_SYMBOLS):
                self.assertTrue(verify_wasm_graphite.verify(archive, metadata))

    def test_symbol_filter_does_not_reject_triangle_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = self.metadata(root)
            archive = root / "slice.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                self.add_patches(bundle)
                bundle.writestr(verify_wasm_graphite.METADATA_PATH, metadata.read_bytes())
            with patch.object(verify_wasm_graphite, "symbols",
                              return_value=GRAPHITE_SYMBOLS + "00000001 T drawTriangles()"):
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
                self.add_patches(bundle)
            with patch.object(verify_wasm_graphite, "symbols",
                              return_value=GRAPHITE_SYMBOLS):
                problems = verify_wasm_graphite.verify(archive, metadata)
            self.assertTrue(any("packaged metadata" in problem for problem in problems))

    def test_symbol_extraction_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "slice.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("../../outside.a", b"not an archive")
            with self.assertRaisesRegex(ValueError, "escapes extraction root"):
                verify_wasm_graphite.symbols(archive)


class GraphiteWasmPatchTests(unittest.TestCase):
    def test_patch_leaves_capability_settings_to_skia(self):
        root = Path(__file__).resolve().parent.parent
        text = (root / "patches/dawn_graphite_webgpu_emscripten.patch").read_text(encoding="utf-8")
        self.assertNotIn("__skiaGraphiteCaps", text)
        self.assertNotIn("EM_ASM", text.upper())
        # Only the Skia sources: the port file's comment names SetImmediates.
        dawn = [section for section in text.split("\n--- a/")
                if "\n+++ b/src/gpu/graphite/dawn/" in section]
        self.assertTrue(dawn)
        # Context lines count too: changing a guard around one of these changes its behaviour.
        for name in ("fStorageBufferSupport", "fUsePushConstantsForIntrinsicConstants",
                     "SetImmediates", "immediateSize"):
            with self.subTest(name=name):
                self.assertFalse(any(name in section for section in dawn))


if __name__ == "__main__":
    unittest.main()
