#!/usr/bin/env python3
"""Tests for check_wasm_package: link-and-run and SIMD feature checks."""

import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

import check_wasm_package as tool

EMCC = shutil.which("emcc")
NODE = shutil.which("node")

PROBE_CONSUMER = '''
#include <cstdio>
extern "C" int probe();
int main() { std::printf("%d\\n", probe()); return 0; }
'''
MISSING_CONSUMER = '''
extern "C" int not_in_any_archive();
int main() { return not_in_any_archive(); }
'''


def wasm_with_features(*features: str) -> bytes:
    body = bytes([len(features)])
    for name in features:
        body += b"+" + bytes([len(name)]) + name.encode()
    payload = bytes([len("target_features")]) + b"target_features" + body
    return b"\0asm\1\0\0\0" + b"\0" + bytes([len(payload)]) + payload


class FeatureParserTests(unittest.TestCase):
    def test_reads_the_target_features_section(self):
        self.assertEqual(tool.target_features(wasm_with_features("simd128", "sign-ext")), {"simd128", "sign-ext"})
        self.assertEqual(tool.target_features(b"\0asm\1\0\0\0"), set())

    def test_rejects_other_files(self):
        with self.assertRaises(ValueError):
            tool.target_features(b"not wasm")


class ToolchainPresentTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("WASM_TESTS_REQUIRE_EMCC"), "CI sets this so the link tests cannot skip")
    def test_ci_has_emcc_and_node(self):
        self.assertTrue(EMCC and NODE, "emcc and node are required for the link-and-run tests")


@unittest.skipUnless(EMCC and NODE, "needs emcc and node")
class LinkAndRunTests(unittest.TestCase):
    def package(self, root: Path, simd: bool, defines_probe: bool = True) -> Path:
        src = root / "probe.cpp"
        src.write_text('extern "C" int probe() { return 7; }\n' if defines_probe else "int unrelated;\n")
        obj = root / "probe.o"
        flags = ["-msimd128"] if simd else []
        subprocess.run([EMCC, "-c", *flags, str(src), "-o", str(obj)], check=True, capture_output=True)
        lib = root / "libprobe.a"
        subprocess.run([EMCC.replace("emcc", "emar"), "rcs", str(lib), str(obj)], check=True, capture_output=True)
        archive = root / "pkg.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.write(lib, "wasm/lib/Release/libprobe.a")
        return archive

    def check(self, archive, variant, consumer=PROBE_CONSUMER):
        with tempfile.TemporaryDirectory() as inc:
            return tool.check(EMCC, archive, variant, consumer, NODE, Path(inc))

    def test_scalar_and_simd_archives_pass_their_own_variant_only(self):
        for simd, variant, ok in ((False, "scalar", True), (True, "simd", True),
                                  (False, "simd", False), (True, "scalar", False)):
            with self.subTest(simd=simd, variant=variant), tempfile.TemporaryDirectory() as tmp:
                archive = self.package(Path(tmp), simd)
                self.assertEqual(self.check(archive, variant) == [], ok)

    def test_an_unresolved_symbol_fails_the_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self.package(Path(tmp), False)
            problems = self.check(archive, "scalar", MISSING_CONSUMER)
            self.assertTrue(problems and "linking the consumer" in problems[0], problems)

    def test_an_archive_missing_a_symbol_the_consumer_needs_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self.package(Path(tmp), False, defines_probe=False)
            self.assertTrue(self.check(archive, "scalar"))


if __name__ == "__main__":
    unittest.main()
