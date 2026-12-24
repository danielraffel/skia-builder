#!/usr/bin/env python3
"""Tests for check_wasm_package: link-and-run and SIMD feature checks."""

import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import check_wasm_package as tool

EMCC = shutil.which("emcc")
NODE = shutil.which("node")

PROBE_CONSUMER = '''
#include <cstdio>
extern "C" int probe();
int main() { int v = probe(); std::printf("%d\\n", v); return v == 7 ? 0 : 1; }
'''
# Fails unless a longjmp out of the archive returns to its setjmp.
JUMP_CONSUMER = '''
extern "C" int jump();
int main() { try { throw 1; } catch (int) { return jump() == 7 ? 0 : 1; } return 1; }
'''
JUMP_SOURCE = '''
#include <setjmp.h>
static jmp_buf where;
__attribute__((noinline)) static void leave() { longjmp(where, 7); }
extern "C" int jump() { int v = setjmp(where); if (!v) leave(); return v; }
'''
MISSING_CONSUMER = '''
extern "C" int not_in_any_archive();
int main() { return not_in_any_archive(); }
'''
CXX20_CONSUMER = '''
template<class T> concept Integral = requires(T value) { value + 1; };
static_assert(Integral<int>);
extern "C" int probe();
int main() { return probe() == 7 ? 0 : 1; }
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

    def test_collects_features_from_each_target_features_section(self):
        name = b"target_features"
        empty = bytes([len(name)]) + name + b"\0"
        simd = bytes([len(name)]) + name + b"\1+\7simd128"
        wasm = b"\0asm\1\0\0\0" + bytes([0, len(empty)]) + empty
        wasm += bytes([0, len(simd)]) + simd
        self.assertEqual(tool.target_features(wasm), {"simd128"})

    def test_rejects_other_files(self):
        with self.assertRaises(ValueError):
            tool.target_features(b"not wasm")

    def test_rejects_truncated_target_features(self):
        name = b"target_features"
        payload = bytes([len(name)]) + name + b"\x01"
        wasm = b"\0asm\1\0\0\0\0" + bytes([len(payload)]) + payload
        with self.assertRaisesRegex(ValueError, "truncated WebAssembly target feature"):
            tool.target_features(wasm)


class ArchiveParserTests(unittest.TestCase):
    def test_rejects_trailing_bytes_and_truncated_members(self):
        with tempfile.TemporaryDirectory() as tmp:
            trailing = Path(tmp) / "trailing.a"
            trailing.write_bytes(b"!<arch>\ntrailing")
            with self.assertRaisesRegex(ValueError, "truncated ar header"):
                list(tool.archive_members(trailing))

            header = bytearray(
                b"member.o/".ljust(16, b" ")
                + b"0".ljust(12, b" ")
                + b"0".ljust(6, b" ")
                + b"0".ljust(6, b" ")
                + b"100644".ljust(8, b" ")
                + b"10".ljust(10, b" ")
                + b"`\n"
            )
            special = bytearray(b"//".ljust(16, b" ") + b" " * 32 + b"0".ljust(10, b" ") + b"`\n")
            special_path = Path(tmp) / "special.a"
            special_path.write_bytes(b"!<arch>\n" + special)
            self.assertEqual(list(tool.archive_members(special_path)), [])

            disguised = bytearray(special)
            disguised[:16] = b"__.SYMDEFevil".ljust(16, b" ")
            disguised[16:48] = header[16:48]
            disguised[48:58] = b"0".ljust(10, b" ")
            disguised_path = Path(tmp) / "disguised.a"
            disguised_path.write_bytes(b"!<arch>\n" + disguised)
            with self.assertRaisesRegex(ValueError, "not a WebAssembly object"):
                list(tool.archive_members(disguised_path))

            leading = bytearray(header)
            leading[:16] = b" /".ljust(16, b" ")
            leading[48:58] = b"0".ljust(10, b" ")
            leading_path = Path(tmp) / "leading.a"
            leading_path.write_bytes(b"!<arch>\n" + leading)
            with self.assertRaisesRegex(ValueError, "not a WebAssembly object"):
                list(tool.archive_members(leading_path))

            control = bytearray(header)
            control[:16] = b"/\t".ljust(16, b" ")
            control[48:58] = b"0".ljust(10, b" ")
            control_path = Path(tmp) / "control.a"
            control_path.write_bytes(b"!<arch>\n" + control)
            with self.assertRaisesRegex(ValueError, "not a WebAssembly object"):
                list(tool.archive_members(control_path))

            non_ascii = bytearray(header)
            non_ascii[:16] = b"\xff.o/".ljust(16, b" ")
            non_ascii[48:58] = b"0".ljust(10, b" ")
            non_ascii_path = Path(tmp) / "non-ascii.a"
            non_ascii_path.write_bytes(b"!<arch>\n" + non_ascii)
            with self.assertRaisesRegex(ValueError, "non-ASCII member name"):
                list(tool.archive_members(non_ascii_path))

            truncated = Path(tmp) / "truncated.a"
            truncated.write_bytes(b"!<arch>\n" + header + b"abc")
            with self.assertRaisesRegex(ValueError, "truncated member"):
                list(tool.archive_members(truncated))

            bad_trailer = Path(tmp) / "bad-trailer.a"
            bad_header = bytearray(header)
            bad_header[58:60] = b"xx"
            bad_trailer.write_bytes(b"!<arch>\n" + bad_header)
            with self.assertRaisesRegex(ValueError, "invalid ar header trailer"):
                list(tool.archive_members(bad_trailer))

            bad_size = Path(tmp) / "bad-size.a"
            bad_header = bytearray(header)
            bad_header[48:58] = b"bad       "
            bad_size.write_bytes(b"!<arch>\n" + bad_header)
            with self.assertRaisesRegex(ValueError, "invalid member size"):
                list(tool.archive_members(bad_size))

            for start, end, value, message in (
                (16, 28, b"-1", "invalid timestamp"),
                (16, 28, b"\t0", "invalid timestamp"),
                (28, 34, b"x", "invalid uid"),
                (34, 40, b"x", "invalid gid"),
                (40, 48, b"9", "invalid mode"),
            ):
                with self.subTest(message=message):
                    bad_field = bytearray(header)
                    bad_field[start:end] = value.ljust(end - start, b" ")
                    candidate = Path(tmp) / (message.replace(" ", "-") + ".a")
                    candidate.write_bytes(b"!<arch>\n" + bad_field)
                    with self.assertRaisesRegex(ValueError, message):
                        list(tool.archive_members(candidate))

            bad_padding = Path(tmp) / "bad-padding.a"
            bad_field = bytearray(header)
            bad_field[48:58] = b"1".ljust(10, b" ")
            bad_padding.write_bytes(b"!<arch>\n" + bad_field + b"x!")
            with self.assertRaisesRegex(ValueError, "invalid padding byte"):
                list(tool.archive_members(bad_padding))


class PackageExtractionTests(unittest.TestCase):
    def test_rejects_unsafe_and_oversized_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unsafe = root / "unsafe.zip"
            with zipfile.ZipFile(unsafe, "w") as bundle:
                bundle.writestr("../escape", "x")
            with self.assertRaisesRegex(ValueError, "unsafe member path"):
                tool.extract_package(unsafe, root / "unsafe-out")

            oversized = root / "oversized.zip"
            with zipfile.ZipFile(oversized, "w") as bundle:
                bundle.writestr("one", "x")
                bundle.writestr("two", "x")
            with mock.patch.object(tool, "MAX_PACKAGE_ENTRIES", 1):
                with self.assertRaisesRegex(ValueError, "package member limit"):
                    tool.extract_package(oversized, root / "oversized-out")


class ToolchainPresentTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("WASM_TESTS_REQUIRE_EMCC"), "CI sets this so the link tests cannot skip")
    def test_ci_has_emcc_and_node(self):
        self.assertTrue(EMCC and NODE, "emcc and node are required for the link-and-run tests")


class ObjdumpResolverTests(unittest.TestCase):
    def test_empty_emcc_output_uses_emsdk_objdump(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            emsdk = root / "emsdk"
            objdump = emsdk / "upstream" / "bin" / "llvm-objdump"
            objdump.parent.mkdir(parents=True)
            objdump.write_text("#!/bin/sh\n")
            objdump.chmod(0o755)
            with mock.patch.dict(os.environ, {"EMSDK": str(emsdk)}), \
                    mock.patch.object(tool.subprocess, "run", return_value=mock.Mock(stdout="")):
                self.assertEqual(tool.resolve_objdump(str(root / "emcc")), str(objdump))

    def test_cxx_link_uses_the_emplusplus_driver_beside_emcc(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            emcc = root / "emcc"
            emxx = root / "em++"
            emcc.write_text("")
            emxx.write_text("")
            emcc.chmod(0o755)
            emxx.chmod(0o755)
            with mock.patch("check_wasm_package.shutil.which", return_value=None):
                self.assertEqual(tool.resolve_emxx(str(emcc)), str(emxx))


@unittest.skipUnless(EMCC and NODE, "needs emcc and node")
class LinkAndRunTests(unittest.TestCase):
    def package(self, root: Path, simd: bool, defines_probe: bool = True, extra_simd: bool = False) -> Path:
        src = root / "probe.cpp"
        # A vector add, so a SIMD build really emits SIMD instructions.
        src.write_text('typedef int v4 __attribute__((vector_size(16)));\n'
                       'extern "C" int probe() { volatile v4 a = {1, 2, 3, 4}; v4 b = a + a;\n'
                       '  return b[0] + b[1] + b[2] + b[3] - 13; }\n' if defines_probe else "int unrelated;\n")
        obj = root / "probe.o"
        flags = ["-msimd128"] if simd else []
        subprocess.run([EMCC, "-c", *flags, str(src), "-o", str(obj)], check=True, capture_output=True)
        lib = root / "libprobe.a"
        objects = [str(obj)]
        if extra_simd:  # an object nothing references, so the linker never pulls it in
            extra = root / "unused.cpp"
            extra.write_text('extern "C" int unused_simd() { return 1; }\n')
            subprocess.run([EMCC, "-c", "-msimd128", str(extra), "-o", str(root / "unused.o")],
                           check=True, capture_output=True)
            objects.append(str(root / "unused.o"))
        subprocess.run([EMCC.replace("emcc", "emar"), "rcs", str(lib), *objects], check=True, capture_output=True)
        archive = root / "pkg.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.write(lib, "wasm/lib/Release/libprobe.a")
        return archive

    def check(self, archive, variant, consumer=PROBE_CONSUMER, exceptions_consumer=PROBE_CONSUMER):
        with tempfile.TemporaryDirectory() as inc:
            return tool.check(EMCC, archive, variant, consumer, NODE, Path(inc),
                              expected=("libprobe.a",), backends=(), whole_flags=(),
                              exceptions_consumer=exceptions_consumer)

    def jump_package(self, root: Path, *flags: str) -> Path:
        archive = self.package(root, False)
        (root / "jump.cpp").write_text(JUMP_SOURCE)
        subprocess.run([EMCC, "-c", *flags, str(root / "jump.cpp"), "-o", str(root / "jump.o")],
                       check=True, capture_output=True)
        subprocess.run([EMCC.replace("emcc", "emar"), "rcs", str(root / "libjump.a"), str(root / "jump.o")],
                       check=True, capture_output=True)
        with zipfile.ZipFile(archive, "a") as bundle:
            bundle.write(root / "libjump.a", "wasm/lib/Release/libjump.a")
        return archive

    def test_a_longjmp_through_javascript_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            problems = self.check(self.jump_package(Path(tmp)), "scalar")
            self.assertTrue(problems and "longjmp through JavaScript" in problems[0], problems)
            self.assertIn("libjump.a:jump.o", problems[0])

    def test_a_wasm_longjmp_works_beside_wasm_exceptions(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self.jump_package(Path(tmp), "-sSUPPORT_LONGJMP=wasm")
            self.assertEqual(self.check(archive, "scalar", exceptions_consumer=JUMP_CONSUMER), [])

    def test_a_failing_exceptions_consumer_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self.package(Path(tmp), False)
            for consumer, message in ((MISSING_CONSUMER, "linking a program with WebAssembly exceptions"),
                                      ("int main() { return 1; }", "failed to run")):
                with self.subTest(message=message):
                    problems = self.check(archive, "scalar", exceptions_consumer=consumer)
                    self.assertTrue(problems and message in problems[0], problems)

    def test_a_simd_tag_without_simd_instructions_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "empty.cpp").write_text('extern "C" int probe() { return 7; }\n')
            subprocess.run([EMCC, "-c", "-msimd128", str(root / "empty.cpp"), "-o", str(root / "e.o")],
                           check=True, capture_output=True)
            subprocess.run([EMCC.replace("emcc", "emar"), "rcs", str(root / "libprobe.a"), str(root / "e.o")],
                           check=True)
            archive = root / "pkg.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.write(root / "libprobe.a", "wasm/lib/Release/libprobe.a")
            problems = self.check(archive, "simd")
            self.assertTrue(problems and "no member contains a SIMD instruction" in problems[0], problems)

    def test_scalar_and_simd_archives_pass_their_own_variant_only(self):
        for simd, variant, ok in ((False, "scalar", True), (True, "simd", True),
                                  (False, "simd", False), (True, "scalar", False)):
            with self.subTest(simd=simd, variant=variant), tempfile.TemporaryDirectory() as tmp:
                archive = self.package(Path(tmp), simd)
                self.assertEqual(self.check(archive, variant) == [], ok)

    def test_a_scalar_archive_with_an_unlinked_simd_member_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self.package(Path(tmp), False, extra_simd=True)
            problems = self.check(archive, "scalar")
            self.assertTrue(problems and "tagged simd128" in problems[0], problems)

    def test_the_consumer_uses_skias_trivial_abi(self):
        self.assertIn("-DSK_TRIVIAL_ABI=[[clang::trivial_abi]]", Path(tool.__file__).read_text())

    def test_both_links_accept_a_cxx20_consumer(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self.package(Path(tmp), False)
            self.assertEqual(self.check(archive, "scalar", CXX20_CONSUMER), [])

    def test_duplicate_definitions_do_not_hide_unresolved_members(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = self.package(root, False)
            (root / "duplicate.cpp").write_text('extern "C" int unused() { return 9; }\n')
            subprocess.run([EMCC, "-c", str(root / "duplicate.cpp"), "-o", str(root / "duplicate.o")],
                           check=True, capture_output=True)
            subprocess.run([EMCC.replace("emcc", "emar"), "rcs", str(root / "libduplicate.a"),
                            str(root / "duplicate.o")], check=True, capture_output=True)
            (root / "other.cpp").write_text('extern "C" int unused() { return 9; }\n')
            subprocess.run([EMCC, "-c", str(root / "other.cpp"), "-o", str(root / "other.o")],
                           check=True, capture_output=True)
            subprocess.run([EMCC.replace("emcc", "emar"), "rcs", str(root / "libother.a"),
                            str(root / "other.o")], check=True, capture_output=True)
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.write(root / "libprobe.a", "wasm/lib/Release/libprobe.a")
                bundle.write(root / "libduplicate.a", "wasm/lib/Release/libduplicate.a")
                bundle.write(root / "libother.a", "wasm/lib/Release/libother.a")
            self.assertEqual(self.check(archive, "scalar"), [])

            (root / "duplicate.cpp").write_text('extern "C" int absent();\nextern "C" int unused() { return absent(); }\n')
            subprocess.run([EMCC, "-c", str(root / "duplicate.cpp"), "-o", str(root / "duplicate.o")],
                           check=True, capture_output=True)
            subprocess.run([EMCC.replace("emcc", "emar"), "rcs", str(root / "libduplicate.a"),
                            str(root / "duplicate.o")], check=True, capture_output=True)
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.write(root / "libprobe.a", "wasm/lib/Release/libprobe.a")
                bundle.write(root / "libduplicate.a", "wasm/lib/Release/libduplicate.a")
                bundle.write(root / "libother.a", "wasm/lib/Release/libother.a")
            problems = self.check(archive, "scalar")
            self.assertTrue(problems and "force-linking every member" in problems[0], problems)

    def test_an_archive_missing_an_expected_library_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as inc:
            archive = self.package(Path(tmp), False)
            problems = tool.check(EMCC, archive, "scalar", PROBE_CONSUMER, NODE, Path(inc))
            self.assertTrue(problems and "lacks libskia.a" in problems[0], problems)
            self.assertIn("libskunicode_icu.a or libskunicode_libgrapheme.a", problems[0])

    def test_a_disassembly_failure_fails_the_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self.package(Path(tmp), False)
            fake = Path(tmp) / "objdump"
            fake.write_text("#!/bin/sh\necho boom >&2\nexit 1\n")
            fake.chmod(0o755)
            with zipfile.ZipFile(archive) as bundle:
                bundle.extractall(Path(tmp) / "x")
            libs = sorted((Path(tmp) / "x").rglob("lib*.a"))
            with self.assertRaisesRegex(RuntimeError, "cannot disassemble"):
                tool.simd_members(libs, str(fake))

    def test_the_expected_libraries_match_the_build(self):
        build = (Path(tool.__file__).resolve().parent.parent / "build-skia.py").read_text()
        wasm = build[build.index('    "wasm": [\n        "libskia.a"'):]
        wasm = wasm[:wasm.index("],")]
        for name in tool.EXPECTED_LIBS:
            self.assertIn(f'"{name}"', wasm)

    def test_an_unresolved_reference_in_an_unused_member_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = self.package(root, False)
            (root / "broken.cpp").write_text('extern "C" int missing_dep();\nextern "C" int uses_it() { return missing_dep(); }\n')
            subprocess.run([EMCC, "-c", str(root / "broken.cpp"), "-o", str(root / "broken.o")],
                           check=True, capture_output=True)
            subprocess.run([EMCC.replace("emcc", "emar"), "rcs", str(root / "libbroken.a"), str(root / "broken.o")],
                           check=True)
            with zipfile.ZipFile(archive, "a") as bundle:
                bundle.write(root / "libbroken.a", "wasm/lib/Release/libbroken.a")
            problems = self.check(archive, "scalar")
            self.assertTrue(problems and "force-linking every member" in problems[0], problems)

    def test_a_bitcode_member_cannot_be_inspected_and_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "lto.cpp").write_text('extern "C" int probe() { return 7; }\n')
            subprocess.run([EMCC, "-c", "-flto", "-msimd128", str(root / "lto.cpp"), "-o", str(root / "lto.o")],
                           check=True, capture_output=True)
            subprocess.run([EMCC.replace("emcc", "emar"), "rcs", str(root / "libprobe.a"), str(root / "lto.o")],
                           check=True)
            archive = root / "pkg.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.write(root / "libprobe.a", "wasm/lib/Release/libprobe.a")
            problems = self.check(archive, "scalar")
            self.assertTrue(problems and "not a WebAssembly object" in problems[0], problems)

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
