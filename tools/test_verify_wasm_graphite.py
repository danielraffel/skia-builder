import importlib.util
import json
import os
import shutil
import subprocess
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


def listing(skip=(None, None)):
    """What symbols() returns for a complete archive, less one promised symbol."""
    text = GRAPHITE_SYMBOLS
    for library, names in verify_wasm_graphite.PROMISED.items():
        text += f"library {verify_wasm_graphite.LIBRARY_DIR}{library}\n"
        for name in names:
            if (library, name) != skip:
                shown = "D icudt78_dat" if name == "icudt#_dat" else f"T {name}" + ("int)" if name.endswith("(") else "")
                text += f"00000001 {shown}\n"
    return text


COMPLETE_SYMBOLS = listing()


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

    def add_patches(self, bundle, skip=None):
        paths = [verify_wasm_graphite.LIBRARY_DIR + name for name in verify_wasm_graphite.PROMISED]
        paths += [verify_wasm_graphite.HEADER_DIR + name for name in verify_wasm_graphite.HEADERS]
        for path in paths:
            if path != skip:
                bundle.writestr(path, b"")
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
                with patch.object(verify_wasm_graphite, "symbols", return_value=COMPLETE_SYMBOLS):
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
            with patch.object(verify_wasm_graphite, "symbols", return_value=COMPLETE_SYMBOLS + common_api):
                self.assertEqual(verify_wasm_graphite.verify(archive, metadata), [])
            for label, symbol in (("GrDirectContext", "GrDirectContext::flushAndSubmit()"),
                                  ("GrGL", "GrGLGpu::make()")):
                text = COMPLETE_SYMBOLS + f"00000001 T {symbol}"
                with self.subTest(symbol=symbol), patch.object(verify_wasm_graphite, "symbols", return_value=text):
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
            with patch.object(verify_wasm_graphite, "symbols", return_value=COMPLETE_SYMBOLS):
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
                              return_value=COMPLETE_SYMBOLS + "00000001 T drawTriangles()"):
                self.assertEqual(verify_wasm_graphite.verify(archive, metadata), [])

    def test_metadata_requires_effective_graphite_gn_configuration(self):
        text = """For wasm32:\n        skia_enable_graphite = true\n        skia_enable_ganesh = false\n        skia_use_dawn = true\n        skia_use_webgpu = true\n        skia_use_webgl = false\n        skia_use_gl = false\n        skia_use_vulkan = false\n        skia_enable_skparagraph = true\n        skia_enable_skottie = true\n        skia_enable_svg = true\n        skia_use_expat = true\n        skia_use_freetype_woff2 = true\n        skia_use_harfbuzz = true\n        skia_use_icu = true\n        target_os = \"wasm\"\n        target_cpu = \"wasm\"\n"""
        self.assertEqual(effective_graphite_args(text)["target_cpu"], "wasm")
        with self.assertRaisesRegex(ValueError, "skia_use_gl"):
            effective_graphite_args(text.replace("skia_use_gl = false", "skia_use_gl = true"))
        for name in ("skparagraph", "skottie", "svg"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, f"skia_enable_{name}"):
                effective_graphite_args(text.replace(f"skia_enable_{name} = true", f"skia_enable_{name} = false"))

    def test_archive_requires_packaged_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = self.metadata(root)
            archive = root / "slice.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                self.add_patches(bundle)
            with patch.object(verify_wasm_graphite, "symbols",
                              return_value=COMPLETE_SYMBOLS):
                problems = verify_wasm_graphite.verify(archive, metadata)
            self.assertTrue(any("packaged metadata" in problem for problem in problems))

    def check(self, text, skip=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = self.metadata(root)
            archive = root / "slice.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                self.add_patches(bundle, skip)
                bundle.writestr(verify_wasm_graphite.METADATA_PATH, metadata.read_bytes())
            with patch.object(verify_wasm_graphite, "symbols", return_value=text):
                return verify_wasm_graphite.verify(archive, metadata)

    def test_every_promised_library_and_header_must_be_packaged(self):
        self.assertEqual(self.check(COMPLETE_SYMBOLS), [])
        for path in (*(verify_wasm_graphite.LIBRARY_DIR + name for name in verify_wasm_graphite.PROMISED),
                     *(verify_wasm_graphite.HEADER_DIR + name for name in verify_wasm_graphite.HEADERS)):
            with self.subTest(path=path):
                self.assertEqual(self.check(COMPLETE_SYMBOLS, skip=path), [f"archive does not contain {path}"])

    def test_every_promised_symbol_must_be_defined_by_its_own_library(self):
        for library, names in verify_wasm_graphite.PROMISED.items():
            for name in names:
                with self.subTest(library=library, name=name):
                    text = listing(skip=(library, name))
                    expected = [f"{library} does not define {name}"]
                    self.assertEqual(self.check(text), expected)
                    # Neither a reference nor another library's copy counts.
                    marker = f"library {verify_wasm_graphite.LIBRARY_DIR}{library}\n"
                    shown = name.replace("#", "78") + ("int)" if name.endswith("(") else "")
                    self.assertEqual(self.check(text.replace(marker, f"{marker}         U {shown}\n")), expected)
                    self.assertEqual(self.check(f"{text}library other/libcopy.a\n00000001 T {shown}\n"), expected)

    def test_a_longer_symbol_does_not_stand_in_for_a_promised_one(self):
        text = COMPLETE_SYMBOLS.replace("T XML_ParserCreate\n", "T XML_ParserCreateNS\n")
        self.assertEqual(self.check(text), ["libskia.a does not define XML_ParserCreate"])

    def test_the_promise_is_the_library_set_of_the_webgl2_archive(self):
        path = Path(__file__).resolve().parents[1] / "build-skia.py"
        spec = importlib.util.spec_from_file_location("build_skia", path)
        build_skia = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build_skia)
        self.assertEqual(set(verify_wasm_graphite.PROMISED), set(build_skia.LIBS["wasm"]))

    def test_ci_requires_and_runs_instruction_inspection(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/lint.yml").read_text()
        step = workflow.split("- name: Test Wasm packages and provenance with Emscripten")[1].split("- run:")[0]
        self.assertIn("python3 tools/test_verify_wasm_graphite.py", step)
        self.assertIn("upstream/bin", step)

    @unittest.skipUnless((shutil.which("emcc") and shutil.which("emar")) or os.environ.get("WASM_TESTS_REQUIRE_EMCC"), "source emsdk_env.sh")
    def test_graphite_checks_real_instructions_and_rejects_simd_tags_alone(self):
        self.assertTrue(shutil.which("emcc") and shutil.which("emar"), "source emsdk_env.sh")
        scalar = "int add(int a, int b) { return a+b; }"
        vector = "typedef int v4 __attribute__((vector_size(16))); v4 add(v4 a, v4 b) { return a+b; }"
        for source, flags, executes in ((scalar, [], False), (scalar, ["-msimd128"], False),
                                        (vector, ["-msimd128"], True)):
            with self.subTest(source=source, flags=flags), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "probe.c").write_text(source)
                subprocess.run(["emcc", "-O2", *flags, "-c", "probe.c"], cwd=root, check=True)
                subprocess.run(["emar", "rcs", "libskia.a", "probe.o"], cwd=root, check=True)
                archive = root / "probe.zip"
                with zipfile.ZipFile(archive, "w") as bundle:
                    bundle.write(root / "libskia.a", verify_wasm_graphite.LIBRARY_DIR + "libskia.a")
                if flags:
                    with self.assertRaisesRegex(ValueError, "scalar Graphite archive"):
                        verify_wasm_graphite.symbols(archive, emcc="emcc")
                else:
                    self.assertIn("T add", verify_wasm_graphite.symbols(archive, emcc="emcc"))
                if executes:
                    self.assertIn("T add", verify_wasm_graphite.symbols(archive, emcc="emcc", simd=True))
                else:
                    with self.assertRaisesRegex(ValueError, "SIMD instructions"):
                        verify_wasm_graphite.symbols(archive, emcc="emcc", simd=True)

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
