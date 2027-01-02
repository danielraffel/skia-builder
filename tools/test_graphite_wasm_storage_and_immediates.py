#!/usr/bin/env python3
"""The storage buffer and immediates patch: how it applies, and how it is packaged."""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import verify_wasm_graphite
import write_legal_manifest
from test_verify_wasm_graphite import COMPLETE_SYMBOLS

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("build_skia", ROOT / "build-skia.py")
build_skia = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(build_skia)

BASE, FAST = (ROOT / "patches" / name for name in build_skia.GRAPHITE_WASM_PATCHES)
HEADER = "include/gpu/graphite/dawn/DawnBackendContext.h"
CAPS = "src/gpu/graphite/dawn/DawnCaps.cpp"


def hunks(patch: Path):
    """Yield (path, first old line, old lines, line count change) for each hunk."""
    path = None
    for part in re.split(r"(?m)^(?=--- |@@ )", patch.read_text(encoding="utf-8")):
        if part.startswith("--- "):
            path = re.search(r"^\+\+\+ b/(.+)$", part, re.MULTILINE).group(1)
        elif part.startswith("@@ "):
            header, _, body = part.partition("\n")
            lines = body.splitlines()
            old = [line[1:] for line in lines if not line.startswith("+")]
            added = sum(line.startswith("+") for line in lines)
            start = int(re.match(r"@@ -(\d+)", header).group(1))
            if start:  # 0 is a new file
                yield path, start, old, added - sum(line.startswith("-") for line in lines)


def write_unpatched_sources(tree: Path) -> None:
    """Rebuild the parts of Skia both patches touch, at their real line numbers."""
    files: dict[str, dict[int, str]] = {}
    shifts: dict[str, list[tuple[int, int]]] = {}
    for path, start, old, change in hunks(BASE):
        files.setdefault(path, {}).update(enumerate(old, start))
        shifts.setdefault(path, []).append((start, change))
    for path, start, old, _ in hunks(FAST):
        # FAST counts lines after BASE has been applied.
        for first, change in shifts.get(path, []):
            if first < start:
                start -= change
        files.setdefault(path, {}).update(enumerate(old, start))
    for path, lines in files.items():
        target = tree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("".join(lines.get(n, f"// line {n}") + "\n"
                                  for n in range(1, max(lines) + 20)), encoding="utf-8")


class ApplyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tree = Path(directory.name)

    def apply(self, variant: str = "graphite-webgpu") -> None:
        script = build_skia.SkiaBuildScript.__new__(build_skia.SkiaBuildScript)
        script.platform, script.variant = "wasm", variant
        self.addCleanup(os.chdir, os.getcwd())
        with mock.patch.object(build_skia, "SKIA_SRC_DIR", self.tree), \
                contextlib.redirect_stdout(io.StringIO()):
            script.apply_patches()

    def sources(self) -> dict[str, str]:
        return {str(path.relative_to(self.tree)): path.read_text(encoding="utf-8")
                for path in self.tree.rglob("*") if path.is_file()}

    def test_applies_after_the_bindings_patch_and_a_second_run_changes_nothing(self):
        write_unpatched_sources(self.tree)
        self.apply()
        once = self.sources()
        self.assertIn("bool fEnableStorageBuffers = false;", once[HEADER])
        self.assertIn("bool fDisableImmediates = false;", once[HEADER])
        self.assertNotIn("fStorageBufferSupport = false;", once[CAPS])
        self.apply()
        self.assertEqual(self.sources(), once)

    def test_other_wasm_variants_keep_the_sources(self):
        write_unpatched_sources(self.tree)
        before = self.sources()
        self.apply("gpu")
        self.assertEqual(self.sources(), before)

    def test_a_patch_that_no_longer_fits_stops_the_build(self):
        write_unpatched_sources(self.tree)
        caps = self.tree / CAPS
        text = caps.read_text(encoding="utf-8")
        caps.write_text(text.replace("fStorageBufferSupport = false;", "changed();"), encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(subprocess.CalledProcessError) as raised:
            self.apply()
        self.assertIn(FAST.name, raised.exception.cmd[-1])


class ContentTests(unittest.TestCase):
    def test_settings_come_from_the_application_and_the_device_only(self):
        added = "\n".join(line[1:] for line in FAST.read_text(encoding="utf-8").splitlines()
                          if line.startswith("+") and not line.startswith("+++"))
        for name in ("EM_ASM", "EM_JS", "emscripten_run_script", "globalThis", "window."):
            self.assertNotIn(name, added)
        self.assertRegex(added, r"fStorageBufferSupport =\s+backendContext\.fEnableStorageBuffers &&")
        self.assertIn("!backendContext.fDisableImmediates &&", added)
        # A compatibility mode device reports enough per stage, but rejects the shaders.
        self.assertIn("HasFeature(wgpu::FeatureName::CoreFeaturesAndLimits)", added)
        for limit in ("maxStorageBuffersPerShaderStage", "maxDynamicStorageBuffersPerPipelineLayout"):
            self.assertRegex(added, rf"\b{limit} >= kNumStorageBuffers\b")
        self.assertIn("WGSLLanguageFeatureName::ImmediateAddressSpace", added)


class PackageTests(unittest.TestCase):
    def test_the_archive_ships_every_patch_the_build_applies(self):
        self.assertLessEqual(set(build_skia.GRAPHITE_WASM_PATCHES), write_legal_manifest.BUILDER_METADATA)
        workflow = (ROOT / ".github/workflows/build-skia.yml").read_text(encoding="utf-8")
        shipped = re.search(r"for patch in (.+); do\n\s+cp \"patches/\$patch\.patch\"", workflow).group(1)
        self.assertEqual([f"{name}.patch" for name in shipped.split()],
                         list(build_skia.GRAPHITE_WASM_PATCHES))
        self.assertEqual(sorted(build_skia.GRAPHITE_WASM_PATCHES), list(build_skia.GRAPHITE_WASM_PATCHES),
                         "apply_patches() goes by name")

    def test_the_verifier_expects_the_patches_the_build_applies(self):
        self.assertEqual(verify_wasm_graphite.PATCHES, build_skia.GRAPHITE_WASM_PATCHES)

    def metadata(self, root: Path, variant="graphite-webgpu", requested=None) -> Path:
        args = root / "gn_args.txt"
        script = build_skia.SkiaBuildScript.__new__(build_skia.SkiaBuildScript)
        script.config, script.platform, script.variant = "Release", "wasm", variant
        args.write_text(script.generate_gn_args_summary("wasm32"), encoding="utf-8")
        output = root / "metadata.json"
        subprocess.run([sys.executable, str(ROOT / "tools/write_graphite_metadata.py"), str(output),
                        "--skia-commit", "a" * 40, "--dawn-commit", "b" * 40, "--milestone", "161",
                        "--patch", str(BASE), "--patch", str(FAST), "--gn-args-file", str(args),
                        "--variant", requested or variant], check=True, capture_output=True)
        return output

    def test_simd_is_consistent_from_gn_through_packaged_metadata(self):
        variant = "graphite-webgpu-simd"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for generated, requested in ((variant, "graphite-webgpu"), ("graphite-webgpu", variant)):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    self.metadata(root, generated, requested)
                self.assertIn(b"GN summary does not match", error.exception.stderr)
            metadata = self.metadata(root, variant)
            payload = json.loads(metadata.read_bytes())
            self.assertEqual(payload["variant"], variant)
            self.assertIs(payload["gn_args"]["skia_wasm_simd"], True)
            self.assertEqual(payload["compile_flags"],
                             ["-sSUPPORT_LONGJMP=emscripten", "-fexceptions", "-fno-rtti", "-msimd128"])
            archive = root / f"skia-build-wasm-wasm32-{variant}-release.zip"
            prefix = f"build/wasm-{variant}/"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.write(metadata, prefix + "metadata.json")
                for name in verify_wasm_graphite.PROMISED:
                    bundle.writestr(prefix + "lib/Release/" + name, b"")
                for name in verify_wasm_graphite.HEADERS:
                    bundle.writestr(verify_wasm_graphite.HEADER_DIR + name, b"")
                for path in (BASE, FAST):
                    bundle.write(path, prefix + path.name)
            with self.assertRaisesRegex(ValueError, "object inspection"):
                verify_wasm_graphite.verify(archive, metadata, variant)
            listing = COMPLETE_SYMBOLS.replace("wasm-graphite-webgpu/", "wasm-" + variant + "/")
            with mock.patch.object(verify_wasm_graphite, "symbols", return_value=listing) as inspect:
                self.assertEqual(verify_wasm_graphite.verify(archive, metadata, variant, "emcc"), [])
                inspect.assert_called_once_with(archive, emcc="emcc", simd=True)
                self.assertIn("archive name does not match the requested Graphite variant",
                              verify_wasm_graphite.verify(archive, metadata))
                with zipfile.ZipFile(archive, "a") as bundle:
                    bundle.writestr(verify_wasm_graphite.LIBRARY_DIR + "libskia.a", b"")
                self.assertIn("archive contains files for another Wasm variant",
                              verify_wasm_graphite.verify(archive, metadata, variant, "emcc"))
                payload["compile_flags"].remove("-msimd128")
                metadata.write_text(json.dumps(payload))
                self.assertIn("metadata does not match the requested Graphite SIMD mode",
                              verify_wasm_graphite.verify(archive, metadata, variant, "emcc"))

    def test_metadata_tracks_the_graphite_exception_abi(self):
        from write_graphite_metadata import graphite_compile_flags
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = json.loads(self.metadata(root).read_text())
            self.assertEqual(metadata["compile_flags"],
                             ["-sSUPPORT_LONGJMP=emscripten", "-fexceptions", "-fno-rtti"])
            summary = (root / "gn_args.txt").read_text()
            for old, new in (("-fexceptions", "-fno-exceptions"),
                             ("SUPPORT_LONGJMP=emscripten", "SUPPORT_LONGJMP=wasm"),
                             ("extra_cflags_cc", "missing_flags")):
                with self.subTest(old=old), self.assertRaisesRegex(ValueError, "extra_cflags"):
                    graphite_compile_flags(summary.replace(old, new))

    def test_metadata_names_both_patches_and_the_verifier_checks_both(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(verify_wasm_graphite, "symbols", return_value=COMPLETE_SYMBOLS):
            root = Path(directory)
            metadata = self.metadata(root)
            self.assertEqual(json.loads(metadata.read_text(encoding="utf-8"))["patches"],
                             [{"file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                              for path in (BASE, FAST)])

            def problems(fast: bytes | None) -> list[str]:
                archive = root / "slice.zip"
                with zipfile.ZipFile(archive, "w") as bundle:
                    bundle.writestr(verify_wasm_graphite.METADATA_PATH, metadata.read_bytes())
                    for name in verify_wasm_graphite.PROMISED:
                        bundle.writestr(verify_wasm_graphite.LIBRARY_DIR + name, b"")
                    for name in verify_wasm_graphite.HEADERS:
                        bundle.writestr(verify_wasm_graphite.HEADER_DIR + name, b"")
                    bundle.writestr(BASE.name, BASE.read_bytes())
                    if fast is not None:
                        bundle.writestr(FAST.name, fast)
                return verify_wasm_graphite.verify(archive, metadata)

            self.assertEqual(problems(FAST.read_bytes()), [])
            self.assertEqual(problems(b"changed"),
                             [f"archive patch digest does not match metadata: {FAST.name}"])
            self.assertEqual(problems(None), [f"archive does not contain the metadata patch {FAST.name}"])


if __name__ == "__main__":
    unittest.main()
