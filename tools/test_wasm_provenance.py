#!/usr/bin/env python3
"""Exercise the Wasm workflow step with Ninja and a real Emscripten SDK."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import yaml

import require_wasm_archives
import write_emsdk_toolchain_receipt as emsdk_receipt
import write_legal_manifest as legal

REPO = Path(__file__).resolve().parents[1]
EMSDK = os.environ.get("EMSDK")


def pin_checkout(repo: Path) -> str:
    git = ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "--allow-empty", "-qm", "Fixture"], check=True)
    return subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()


class WasmProvenanceTest(unittest.TestCase):
    def test_no_native_flags_in_any_wasm_variant(self):
        for variant in ("gpu", "gpu-simd", "graphite-webgpu", "graphite-webgpu-simd"):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                args = "-fvisibility=hidden -fvisibility-inlines-hidden"
                if variant.startswith("graphite"):
                    args += " -fexceptions -sSUPPORT_LONGJMP=emscripten -fno-rtti"
                if variant.endswith("-simd"):
                    args += " -msimd128"
                for added in ("", "-funwind-tables", "-fasynchronous-unwind-tables",
                              "-fvisibility=protected", "-fvisibility=hidden"):
                    (root / "build.ninja").write_text(
                        f"rule cxx\n  command = em++ {args} {added} -c $in -o $out\n"
                        "build probe.o: cxx probe.cpp\n")
                    if added:
                        with self.assertRaisesRegex(ValueError, "native flags"):
                            emsdk_receipt.compile_flags(root)
                    else:
                        flags = emsdk_receipt.compile_flags(root)
                        self.assertEqual("-msimd128" in flags, variant.endswith("-simd"))

    @unittest.skipUnless(EMSDK or os.environ.get("WASM_TESTS_REQUIRE_EMCC"), "source emsdk_env.sh")
    def test_workflow_writes_and_proves_both_rows(self):
        self.assertIsNotNone(EMSDK, "source emsdk_env.sh before running the Wasm provenance test")
        steps = yaml.safe_load((REPO / ".github/workflows/build-skia.yml").read_text())["jobs"]["build-skia"]["steps"]
        names = [step.get("name") for step in steps]
        step = steps[names.index("Write and prove Wasm legal manifest and toolchain receipt")]
        self.assertLess(names.index("Package binaries"), steps.index(step))
        self.assertLess(steps.index(step), names.index("Upload artifact"))
        self.assertIn("matrix.platform == 'wasm'", step["if"])
        self.assertIn("!inputs.test_mode", step["if"])
        self.assertIn("provenance-assets/*.json", steps[names.index("Upload artifact")]["with"]["path"])

        sdk = Path(EMSDK) / "upstream"
        emcc = sdk / "emscripten/emcc"
        banner = subprocess.check_output([str(emcc), "--version"], text=True).splitlines()[0]
        pin = banner.split(") ", 1)[1].split()[0]

        for variant, stem in (("gpu", require_wasm_archives.SCALAR),
                              ("gpu-simd", require_wasm_archives.SIMD),
                              ("graphite-webgpu", "skia-build-wasm-wasm32-graphite-webgpu-release"),
                              ("graphite-webgpu-simd", "skia-build-wasm-wasm32-graphite-webgpu-simd-release")):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp).resolve()
                (work / "tools").symlink_to(REPO / "tools")
                (work / "LICENSE").symlink_to(REPO / "LICENSE")
                src = work / "build/src/skia"
                dawn = src / "third_party/externals/dawn"
                dawn.mkdir(parents=True)
                skia_commit, dawn_commit = pin_checkout(src), pin_checkout(dawn)
                (src / "LICENSE").write_text("Skia fixture BSD license\n")
                (src / "probe.c").write_text('#include "sdk-header.h"\nint probe(void) { return VALUE; }\n')
                (src / "bin").mkdir()
                activator = src / "bin/activate-emsdk"
                activator.write_text(f"EMSDK_VERSION = {pin!r}\n")
                gn = src / "bin/gn"
                gn.write_text("#!/bin/sh\n"
                              'case "$1:$4" in\n'
                              '  ls:) echo "//:skia" ;;\n'
                              '  desc:outputs) echo "//out/libskia.wasm.a" ;;\n'
                              '  desc:deps) echo "//:probe" ;;\n'
                              "  *) exit 1 ;;\nesac\n")
                gn.chmod(0o755)
                upstream = src / emsdk_receipt.SDK_PATH / "upstream"
                upstream.mkdir(parents=True)
                (upstream / "emscripten").symlink_to(sdk / "emscripten")
                (upstream / "bin").symlink_to(sdk / "bin")
                (upstream / "sdk-header.h").write_text("#define VALUE 7\n")

                out = work / f"build/tmp/skia/wasm_Release_wasm32_{variant}"
                out.mkdir(parents=True)
                simd = variant.endswith("-simd")
                flags = "-pthread -msimd128" if simd else "-pthread"
                (out / "toolchain.ninja").write_text(
                    f"rule cc\n  command = {upstream}/emscripten/emcc -nostdinc -I{upstream} "
                    "$flags -MD -MF $out.d -c $in -o $out\n  depfile = $out.d\n  deps = gcc\n"
                    f"rule cxx\n  command = {upstream}/emscripten/em++ -c $in -o $out\n"
                    f"rule alink\n  command = {upstream}/emscripten/emar rcs $out $in\n")
                (out / "build.ninja").write_text(
                    f"include toolchain.ninja\nflags = {flags}\n"
                    f"build obj/probe.o: cc {src}/probe.c\n"
                    "build libskia.wasm.a: alink obj/probe.o\n")
                subprocess.run(["ninja", "-C", str(out)], check=True, capture_output=True)
                archive = work / f"{stem}.zip"
                library = f"build/wasm-{variant}/lib/Release/libskia.a"
                with zipfile.ZipFile(archive, "w") as package:
                    package.write(out / "libskia.wasm.a", library)
                    package.writestr(f"build/wasm-{variant}/gn_args.txt", f"Variant = {variant}\n")
                env = {**os.environ, "CONFIG": "Release", "ARCH": "wasm32", "VARIANT": variant,
                       "ARCHIVE": archive.name, "SKIA_REVISION": skia_commit, "DAWN_REVISION": dawn_commit}
                result = subprocess.run(["bash", "-c", step["run"]], cwd=work, env=env,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                records = work / "provenance-assets"
                self.assertEqual(len(list(records.iterdir())), 2)
                manifest = next(records.glob(f"{stem}.legal-manifest.sha256-*.json"))
                receipt = next(records.glob(f"{stem}.emsdk-toolchain.sha256-*.json"))
                for asset in (manifest, receipt):
                    self.assertTrue(asset.name.endswith(f".sha256-{legal.sha256_file(asset)}.json"))

                inventory = json.loads(manifest.read_bytes())
                self.assertEqual(inventory["schema"], legal.SCHEMA)
                self.assertEqual(inventory["cell"]["variant"], variant)
                self.assertEqual(inventory["gaps"], [])
                self.assertEqual(inventory["toolchain_inputs"][str(upstream / "sdk-header.h")],
                                 legal.sha256_file(upstream / "sdk-header.h"))
                members = inventory["static_archives"][library]["slices"]["wasm32"]["members"]
                self.assertEqual(members[0]["licenses"], ["source:LICENSE"])
                self.assertEqual(inventory["target_graph"]["wasm32"]["libskia.a"],
                                 {"label": "//:skia", "deps_all": ["//:probe"]})

                toolchain = json.loads(receipt.read_bytes())
                self.assertEqual(toolchain["schema"], emsdk_receipt.SCHEMA)
                self.assertEqual(toolchain["archive"]["sha256"], legal.sha256_file(archive))
                self.assertEqual(toolchain["emsdk"]["version"], pin)
                self.assertEqual(toolchain["compiler"]["emcc"]["version"], banner)
                self.assertIn("clang version", toolchain["compiler"]["clang"]["version"])
                self.assertEqual(toolchain["compiler"]["target_triple"], "wasm32-unknown-emscripten")
                self.assertEqual(toolchain["wasm"], {"simd": simd, "compile_flags": sorted(flags.split())})
                self.assertEqual("simd128" in toolchain["observed"]["target_features"], simd)

                other_stem = require_wasm_archives.SCALAR if simd else require_wasm_archives.SIMD
                other = archive.rename(work / f"{other_stem}.zip")
                with self.assertRaisesRegex(ValueError, "must agree on SIMD"):
                    emsdk_receipt.build_receipt(other, src, out)
                other.rename(archive)
                probe_out = emsdk_receipt.Probe.out

                def different_backend(probe, args, **kwargs):
                    output = probe_out(probe, args, **kwargs)
                    return output.replace("InstalledDir: ", "InstalledDir: /other/sdk/") if args[1] == "-v" else output

                with patch.object(emsdk_receipt.Probe, "out", different_backend):
                    with self.assertRaisesRegex(ValueError, "does not report the bundled clang"):
                        emsdk_receipt.build_receipt(archive, src, out)
                activator.write_text("EMSDK_VERSION = '0.0.0'\n")
                with self.assertRaisesRegex(ValueError, "expected emsdk 0.0.0"):
                    emsdk_receipt.build_receipt(archive, src, out)


if __name__ == "__main__":
    unittest.main()
