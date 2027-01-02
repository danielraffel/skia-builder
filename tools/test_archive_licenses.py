#!/usr/bin/env python3
"""License texts inside the Graphite WebGPU archive: packing, checking and wiring."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import warnings
import zipfile
from pathlib import Path

import yaml

import archive_licenses as licenses
import write_legal_manifest as legal

REPO = Path(__file__).resolve().parents[1]
NAME = "skia-build-wasm-wasm32-graphite-webgpu-release.zip"
LIBRARY = "build/wasm-graphite-webgpu/lib/Release/libskia.a"
ZLIB = licenses.LICENSE_DIR + "source/third_party/externals/zlib/LICENSE"
ZLIB_ID = "source:third_party/externals/zlib/LICENSE"
FULL_ID = "source:third_party/externals/zlib/docs/FULL.TXT"
README_ID = "source:third_party/externals/zlib/README.ijg"
NOTICE_TEXT = b'// Copyright (c) 2019, "WebGPU native" developers\n//\n// Redistribution and use\n'
UNICODE_TEXT = b"// Copyright (c) 2022 Unicode, Inc.\n// Permission is hereby granted\n"
KHRONOS_TEXT = b"/*\n** Copyright (c) 2016 The Khronos Group Inc.\n** Permission is hereby granted\n*/"
SPIRV_TEXT = b"/*\n** Copyright (c) 2024 The Khronos Group Inc.\n** License: MIT\n*/"
VULKAN_TEXT = b"/*\n** Copyright 2026 Valve Corporation\n** SPDX-License-Identifier: Apache-2.0\n*/\n"
GRANT_TEXT = (b"/*\n * title.c\n *\n * Copyright 2013 Adobe Systems Incorporated.\n *\n"
              b" * Each contributor grants a patent license.\n */\n")
NOTICES = licenses.member_path(licenses.NOTICES)
APACHE_TEXT = b"Apache License\nVersion 2.0, January 2004\nEND OF TERMS AND CONDITIONS\n"
VULKAN = "build/include/include/third_party/vulkan/vk.h"
PATCH = "build/wasm-graphite-webgpu/dawn_graphite_webgpu_emscripten.patch"
PATCH_TEXT = "--- a/third_party/externals/zlib/inflate.c\n+++ b/x\n--- /dev/null\n+++ b/new.py\n"
FULL = licenses.LICENSE_DIR + "source/third_party/externals/zlib/docs/FULL.TXT"
ZLIB_TEXT = (b"See `docs/FULL.TXT` and [README.ijg](README.ijg).\n"
             b"Call `inflate()`, [zlib](https://zlib.net/x.html) or [below](#terms).\n")


class ArchiveLicenseTest(unittest.TestCase):
    """A two-source tree built by real ninja; ``cp`` stands in for the compiler."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.src = self.tmp / "src"
        dawn = self.src / "third_party/externals/dawn"
        zlib = self.src / "third_party/externals/zlib"
        dawn.mkdir(parents=True)
        zlib.mkdir(parents=True)
        (self.src / "include").mkdir()
        (zlib / "docs").mkdir()
        # Identical texts must still give one file per license.
        (self.src / "LICENSE").write_text("BSD\n")
        (zlib / "docs/FULL.TXT").write_text("BSD\n")
        (zlib / "README.ijg").write_text("see `not/followed.h`\n")
        (zlib / "LICENSE").write_bytes(ZLIB_TEXT)
        (dawn / "LICENSE").write_text("Dawn\n")
        self.sdk = self.tmp / "sdk"
        self.header = self.sdk / "emscripten/cache/ports/emdawnwebgpu_pkg/webgpu/webgpu.h"
        self.vulkan = self.src / "include/third_party/vulkan/vk.h"
        headers = {self.header: NOTICE_TEXT + b"\n// The API.\n", self.vulkan: VULKAN_TEXT,
                   self.sdk / "a_table.h": b"// LLVM\n\n" + UNICODE_TEXT + b"\nint a;\n",
                   self.sdk / "b_table.h": UNICODE_TEXT + b"\nint b;\n",
                   self.src / "sksl/GLSL.h": KHRONOS_TEXT + b"\nint g;\n",
                   self.src / "sksl/spirv.h": SPIRV_TEXT + b"\n",
                   self.src / "third_party/externals/wuffs/LICENSE": APACHE_TEXT}
        self.generated = self.tmp / "out/gen/table.h"
        headers[self.generated] = b"// Copyright 2025 Table Authors\nint t;\n"
        for path, data in headers.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (self.vulkan.parent / "LICENSE").write_text("Google\n")
        (self.sdk / "emscripten/LICENSE").write_text("Emscripten\n")
        (self.src / "include/core.h").write_text("int core(void);\n")
        (self.src / "core.c").write_text("core\n")
        (zlib / "inflate.c").write_bytes(GRANT_TEXT + b"inflate\n")
        self.commits = {}
        for name, repo in (("dawn", dawn), ("skia", self.src)):
            git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "commit", "--allow-empty", "-qm", name], check=True)
            self.commits[name] = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        self.out = self.tmp / "out"
        self.out.mkdir(exist_ok=True)
        (self.out / "build.ninja").write_text(
            "rule cc\n  command = cp $in $out && echo '$out: $in $header' > $out.d\n"
            "  depfile = $out.d\n  deps = gcc\n"
            f"build obj/core.o: cc ../src/core.c\n"
            f"  header = {' '.join(str(p) for p in headers if p.suffix == '.h' and p != self.vulkan)}\n"
            "build obj/inflate.o: cc ../src/third_party/externals/zlib/inflate.c\n")
        subprocess.run(["ninja", "-C", str(self.out)], check=True, capture_output=True)
        # Written here because Apple's ar drops members that are not Mach-O.
        library = b"!<arch>\n"
        for name in ("core.o", "inflate.o"):
            data = (self.out / "obj" / name).read_bytes()
            header = f"{name + '/':<16}{0:<12}{0:<6}{0:<6}{644:<8}{len(data):<10}`\n"
            library += header.encode() + data + b"\n" * (len(data) & 1)
        self.builder = self.tmp / "builder"
        self.builder.mkdir()
        (self.builder / "LICENSE").write_text("MIT\n")
        self.archive = self.tmp / NAME
        with zipfile.ZipFile(self.archive, "w") as bundle:
            bundle.write(self.src / "include/core.h", "build/include/core.h")
            bundle.write(self.vulkan, VULKAN)
            bundle.writestr(LIBRARY, library)
            bundle.writestr("build/wasm-graphite-webgpu/gn_args.txt", "summary\n")
            bundle.writestr(PATCH, PATCH_TEXT)
        self.roots = {"source": self.src, "builder": self.builder, "toolchain": self.sdk,
                      "generated:wasm32": self.out}

    def manifest(self, variant="graphite-webgpu"):
        graph = legal.BuildGraph(self.src, {"wasm32": self.out}, "ninja", builder_root=self.builder,
                                 toolchain_roots=[self.sdk])
        cell = {"platform": "wasm", "variant": variant, "configuration": "Release",
                "architectures": ["wasm32"]}
        return legal.build_manifest(self.archive, graph, cell, expected_revisions=self.commits)

    def packed(self):
        licenses.pack(self.archive, self.manifest(), self.roots)
        return self.manifest()

    def rewrite(self, manifest, changes):
        """Replace (or with None, drop) members, then rebind the manifest to the new bytes."""
        with zipfile.ZipFile(self.archive) as bundle:
            members = {info.filename: bundle.read(info) for info in bundle.infolist()}
        members.update(changes)
        with zipfile.ZipFile(self.archive, "w") as bundle:
            for name, data in members.items():
                if data is not None:
                    bundle.writestr(name, data)
        manifest["archive"]["sha256"] = legal.sha256_file(self.archive)

    def assertProblem(self, manifest, message):
        problems = licenses.check(self.archive, manifest)
        self.assertIn(message, problems)

    def index(self):
        with zipfile.ZipFile(self.archive) as bundle:
            return json.loads(bundle.read(licenses.INDEX))

    def test_simd_licenses_are_separate_and_scalar_manifest_is_byte_stable(self):
        with zipfile.ZipFile(self.archive) as z:
            inputs = {key: z.read(key) for key in z.namelist()}
        # The scalar writer used this fixed prefix before variant selection.
        with patch.object(licenses, "license_dir", return_value="build/wasm-graphite-webgpu/licenses/"):
            baseline = legal.canonical_bytes(self.packed())
        scalar = self.archive
        variant = "graphite-webgpu-simd"
        self.archive = self.tmp / NAME.replace("graphite-webgpu", variant)
        with zipfile.ZipFile(self.archive, "w") as z:
            for key, data in inputs.items():
                z.writestr(key.replace("graphite-webgpu", variant), data)
        licenses.pack(self.archive, self.manifest(variant), self.roots)
        manifest = self.manifest(variant)
        self.assertEqual(manifest["gaps"], [])
        self.assertEqual(licenses.check(self.archive, manifest, self.roots), [])
        with zipfile.ZipFile(self.archive) as z:
            self.assertIn("build/wasm-graphite-webgpu-simd/licenses/index.json", z.namelist())
            self.assertNotIn(licenses.INDEX, z.namelist())
        with zipfile.ZipFile(self.archive, "a") as z:
            z.writestr(licenses.INDEX, b"{}")
        self.assertTrue(any("wrong variant" in error for error in licenses.check(self.archive)))
        self.archive = scalar
        self.assertEqual(legal.canonical_bytes(self.manifest()), baseline)

    def test_packed_archive_has_an_exhaustive_manifest_and_passes(self):
        manifest = self.packed()
        self.assertEqual(manifest["gaps"], [])
        self.assertEqual(legal.validate_manifest(manifest, self.archive), [])
        self.assertEqual(licenses.check(self.archive, manifest), [])
        self.assertEqual(licenses.check(self.archive), [])
        rows = {row["id"]: row for row in self.index()["licenses"]}
        self.assertCountEqual(rows, ["builder:LICENSE", "source:LICENSE", licenses.DAWN_LICENSE,
                                        ZLIB_ID, README_ID, FULL_ID, *licenses.REQUIRED[1:],
                                        "source:include/third_party/vulkan/LICENSE"])
        self.assertEqual(rows[ZLIB_ID]["refers_to"], [README_ID, FULL_ID])
        self.assertNotIn("refers_to", rows[FULL_ID])
        for license_id in licenses.HEADER_LICENSES:
            self.assertEqual(rows[license_id]["covers"],
                             [VULKAN if license_id == licenses.APACHE_LICENSE else LIBRARY])
        self.assertEqual(rows[licenses.NOTICES]["covers"], [VULKAN, LIBRARY])
        texts = {licenses.EMSCRIPTEN_LICENSE: b"Emscripten\n", licenses.APACHE_LICENSE: APACHE_TEXT,
                 "headers:webgpu/NOTICE": NOTICE_TEXT, "headers:unicode/NOTICE": UNICODE_TEXT,
                 "headers:khronos/NOTICE": KHRONOS_TEXT + b"\n\n" + SPIRV_TEXT + b"\n"}
        # The patch is under the builder's license and that of the code it changes.
        for license_id in (ZLIB_ID, FULL_ID):
            self.assertEqual(rows[license_id]["covers"], [PATCH, LIBRARY])
        self.assertIn(PATCH, rows["builder:LICENSE"]["covers"])
        self.assertNotIn(PATCH, rows["source:LICENSE"]["covers"])
        self.assertEqual(rows[FULL_ID]["component"], "third_party/externals/zlib")
        self.assertIn(FULL_ID, manifest["licenses"])
        self.assertIn(licenses.DAWN_LICENSE, manifest["static_archives"][LIBRARY]["licenses"])
        with zipfile.ZipFile(self.archive) as bundle:
            self.assertEqual(bundle.read(ZLIB), ZLIB_TEXT)
            for license_id, text in texts.items():
                self.assertEqual(bundle.read(licenses.member_path(license_id)), text)

    def test_a_compiled_header_under_unknown_terms_fails(self):
        table = self.sdk / "b_table.h"
        for text, message in (
                (b"// Copyright (c) 2020 Acme Corp.\n// Redistribution must reproduce this notice.\n",
                 "b_table.h has a copyright notice but no license this tool knows"),
                ("// Copyright © 2019 Acme Corp.\n".encode("latin-1"), "b_table.h has a copyright notice"),
                (b"// Copyright: 2019 Acme Corp.\n", "b_table.h has a copyright notice"),
                (b"// Copyright Acme Corp. 2019\n", "b_table.h has a copyright notice"),
                (b"// Copyright Contributors to the Acme project\n", "b_table.h has a copyright notice"),
                (b"// Copyright - 2019 acme\n", "b_table.h: not a known form of copyright notice"),
                (b"// SPDX-License-Identifier: GPL-3.0-only\n", "b_table.h states the license GPL-3.0-only"),
                (b"/* SPDX-License-Identifier: Apache-2.0 OR MIT */\n", "states the license Apache-2.0 OR MIT")):
            with self.subTest(text=text):
                draft = self.manifest()
                table.write_bytes(text)
                draft["toolchain_inputs"][str(table)] = hashlib.sha256(text).hexdigest()
                with self.assertRaisesRegex(ValueError, message):
                    licenses.pack(self.archive, draft, self.roots)
                table.write_bytes(UNICODE_TEXT + b"\nint b;\n")

    def change_vulkan(self, data):
        """Ship and record another Vulkan header."""
        self.vulkan.write_bytes(data)
        with zipfile.ZipFile(self.archive) as bundle:
            members = {info.filename: bundle.read(info) for info in bundle.infolist()}
        members[VULKAN] = data
        with zipfile.ZipFile(self.archive, "w") as bundle:
            for name, content in members.items():
                bundle.writestr(name, content)

    def test_an_apache_header_with_other_terms_needs_both(self):
        self.change_vulkan(VULKAN_TEXT + UNICODE_TEXT)
        manifest = self.packed()
        self.assertEqual(licenses.check(self.archive, manifest, self.roots), [])
        covers = {row["id"]: row["covers"] for row in self.index()["licenses"]}
        self.assertIn(VULKAN, covers[licenses.APACHE_LICENSE])
        self.assertIn(VULKAN, covers["headers:unicode/NOTICE"])

    def test_an_apache_header_with_other_unicode_terms_fails(self):
        self.change_vulkan(VULKAN_TEXT + b"// Copyright 2026 Unicode, Inc.\n// All rights reserved.\n")
        with self.assertRaisesRegex(ValueError, "does not state the terms that headers:unicode/NOTICE"):
            licenses.pack(self.archive, self.manifest(), self.roots)

    def test_a_shipped_header_under_the_llvm_exception_fails(self):
        self.change_vulkan(b"// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception\n")
        # Another file keeps the Apache text in use.
        (self.sdk / "b_table.h").write_bytes(b"// SPDX-License-Identifier: Apache-2.0\n")
        with self.assertRaisesRegex(ValueError, "is shipped under Apache-2.0 WITH LLVM-exception"):
            licenses.pack(self.archive, self.manifest(), self.roots)

    def test_a_latin_1_line_leaves_other_names_alone(self):
        data = "// Copyright 2019 Björk\n".encode() + "// Copyright © 2020 Émile\n".encode("latin-1")
        self.assertEqual(licenses.copyright_lines(data), ["Copyright 2019 Björk", "Copyright © 2020 Émile"])

    def test_a_wrapped_patent_grant_is_copied_whole(self):
        comment = "/*\n * Copyright 2013 Acme\n * grants a Patent\n * License.\n */"
        self.assertEqual(licenses.file_notices(comment.encode())["Copyright 2013 Acme\n * grants a Patent\n * License.\n */"],
                         comment)

    def test_libwebp_brings_its_patent_grant(self):
        webp = "source:third_party/externals/libwebp/"
        self.assertEqual(licenses.references(webp + "COPYING", "BSD"), [webp + "PATENTS"])

    def test_known_headers_without_their_own_text_pass(self):
        table = self.sdk / "b_table.h"
        for text in (b"// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception\n",
                     b"// Copyright 2017 The Dawn & Tint Authors\n", b"// Copyright 2017 The Emscripten Authors.\n",
                     b"// Copyright (C) 2016 and later: Unicode, Inc. and others.\n// SPDX-License-Identifier: Apache-2.0\n"):
            with self.subTest(text=text):
                before = self.archive.read_bytes()
                draft = self.manifest()
                table.write_bytes(text)
                draft["toolchain_inputs"][str(table)] = hashlib.sha256(text).hexdigest()
                licenses.pack(self.archive, draft, self.roots)
                self.archive.write_bytes(before)
                table.write_bytes(UNICODE_TEXT + b"\nint b;\n")

    def test_a_generated_file_is_read_from_the_build_directory(self):
        self.packed()
        with zipfile.ZipFile(self.archive) as bundle:
            self.assertIn(b"Copyright 2025 Table Authors\n    License: source/LICENSE\n"
                          b"    Example: generated:wasm32:gen/table.h\n", bundle.read(NOTICES))

    def test_a_generated_file_without_its_build_directory_fails(self):
        del self.roots["generated:wasm32"]
        with self.assertRaisesRegex(ValueError, "no checkout to read generated:wasm32:gen/table.h"):
            licenses.pack(self.archive, self.manifest(), self.roots)

    def test_a_renamed_webgpu_port_warns_and_keeps_its_texts(self):
        def output(manifest):
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                licenses.pack(self.archive, manifest, self.roots)
            return errors.getvalue()
        before = self.archive.read_bytes()
        self.assertEqual(output(self.manifest()), "")
        self.archive.write_bytes(before)
        ports = self.sdk / "emscripten/cache/ports"
        (ports / "emdawnwebgpu_pkg").rename(ports / "new_port")
        manifest = self.manifest()
        header = ports / "new_port/webgpu/webgpu.h"
        manifest["toolchain_inputs"] = {str(header) if "emdawnwebgpu_pkg" in name else name: digest
                                        for name, digest in manifest["toolchain_inputs"].items()}
        manifest["toolchain_inputs"][str(header)] = hashlib.sha256(header.read_bytes()).hexdigest()
        manifest["exhaustive"] = True
        warning = output(manifest)
        self.assertIn("::warning::the WebGPU headers moved: expected a folder named emdawnwebgpu_pkg", warning)
        self.assertIn("new_port/webgpu/webgpu.h", warning)
        with zipfile.ZipFile(self.archive) as bundle:
            self.assertEqual(bundle.read(licenses.member_path("headers:webgpu/NOTICE")), NOTICE_TEXT)
            self.assertIn(licenses.member_path(licenses.DAWN_LICENSE), bundle.namelist())

    def test_manifest_of_an_archive_without_license_files_gains_nothing(self):
        self.assertEqual(sorted(self.manifest()["licenses"]), [
            "builder:LICENSE", "source:LICENSE", "source:include/third_party/vulkan/LICENSE", ZLIB_ID])

    def test_reference_missing_from_the_checkout_fails(self):
        draft = self.manifest()
        (self.src / "third_party/externals/zlib/docs/FULL.TXT").unlink()
        message = f"license {ZLIB_ID} refers to {FULL_ID}, which is not a file in its checkout"
        with self.assertRaisesRegex(ValueError, message):
            licenses.pack(self.archive, draft, self.roots)

    def test_reference_leaving_the_component_fails(self):
        for text in ("`../../../../LICENSE`", "[x](/etc/hosts)"):
            with self.assertRaisesRegex(ValueError, "outside its component"):
                licenses.references(ZLIB_ID, text)
        readme = self.src / "third_party/externals/zlib/README.ijg"
        readme.unlink()
        readme.symlink_to(self.src / "LICENSE")
        with self.assertRaisesRegex(ValueError, f"refers to {README_ID}, which is not a file"):
            licenses.pack(self.archive, self.manifest(), self.roots)

    def test_missing_referred_file_fails(self):
        manifest = self.packed()
        self.rewrite(manifest, {FULL: None})
        message = f"license {ZLIB_ID} refers to {FULL_ID}, which the archive does not contain"
        self.assertProblem(manifest, message)
        self.assertProblem(manifest, f"no license text for {FULL_ID}")
        self.assertIn(message, licenses.check(self.archive))

    def test_referred_file_dropped_with_its_index_row_fails(self):
        manifest = self.packed()
        index = self.index()
        index["licenses"] = [row for row in index["licenses"] if row["id"] != FULL_ID]
        next(row for row in index["licenses"] if row["id"] == ZLIB_ID)["refers_to"].remove(FULL_ID)
        self.rewrite(manifest, {FULL: None, licenses.INDEX: json.dumps(index).encode()})
        problems = licenses.check(self.archive)
        self.assertIn(f"license {ZLIB_ID} refers to {FULL_ID}, which the archive does not contain", problems)
        self.assertIn(f"the index misstates what license {ZLIB_ID} refers to", problems)

    def test_dawn_license_absent_from_the_checkout_fails(self):
        draft = self.manifest()
        (self.src / "third_party/externals/dawn/LICENSE").unlink()
        with self.assertRaisesRegex(ValueError, f"license {licenses.DAWN_LICENSE} of the compiled headers "
                                                "is not in its checkout"):
            licenses.pack(self.archive, draft, self.roots)

    def test_emscripten_license_absent_from_the_emsdk_fails(self):
        draft = self.manifest()
        (self.sdk / "emscripten/LICENSE").unlink()
        with self.assertRaisesRegex(ValueError, f"license {licenses.EMSCRIPTEN_LICENSE} of the compiled "
                                                "headers is not in its checkout"):
            licenses.pack(self.archive, draft, self.roots)

    def test_header_license_absent_from_the_archive_fails(self):
        manifest = self.packed()
        self.rewrite(manifest, {licenses.member_path(name): None for name in licenses.REQUIRED})
        for license_id in licenses.REQUIRED:
            message = f"the archive has no {license_id}, which its compiled headers need"
            self.assertProblem(manifest, message)
            self.assertIn(message, licenses.check(self.archive))

    def test_input_other_than_the_recorded_one_fails(self):
        draft = self.manifest()
        other = self.tmp / "other/emscripten"
        other.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "was not compiled from"):
            licenses.pack(self.archive, draft, {**self.roots, "toolchain": other.parent})
        self.header.write_bytes(NOTICE_TEXT + b"int changed;\n")
        with self.assertRaisesRegex(ValueError, "is not the file the manifest records"):
            licenses.pack(self.archive, draft, self.roots)

    def test_header_without_the_terms_it_needs_fails(self):
        spirv, vulkan = self.src / "sksl/spirv.h", self.vulkan
        for path, text, message in (
                (self.header, b"int x;\n", "expected one text for headers:webgpu/NOTICE .* found 0"),
                (self.header, NOTICE_TEXT.replace(b"use", b"no"), "webgpu.h does not state the terms"),
                (self.sdk / "b_table.h", UNICODE_TEXT + b"// changed\n", "headers:unicode/NOTICE .* found 2"),
                (spirv, SPIRV_TEXT.replace(b"MIT", b"other"), "spirv.h does not state the terms"),
                (vulkan, VULKAN_TEXT.replace(b"Apache-2.0", b"X"), "vk.h does not state the terms"),
                (vulkan, b"int x;\n", "no compiled or shipped file needs headers:apache-2.0/LICENSE"),
                (self.src / "third_party/externals/wuffs/LICENSE", b"MIT\n", "not the full Apache 2.0 text")):
            with self.subTest(message):
                before = path.read_bytes()
                path.write_bytes(text)
                self.rewrite({"archive": {}}, {VULKAN: vulkan.read_bytes()})
                with self.assertRaisesRegex(ValueError, message):
                    licenses.pack(self.archive, self.manifest(), self.roots)
                path.write_bytes(before)

    def test_notices_name_the_license_and_an_example(self):
        self.packed()
        with zipfile.ZipFile(self.archive) as bundle:
            text = bundle.read(NOTICES).decode()
        self.assertIn("\nCopyright 2026 Valve Corporation\n    License: headers/apache-2.0/LICENSE\n"
                      "    Example: source:include/third_party/vulkan/vk.h\n", text)
        self.assertIn(GRANT_TEXT.decode().rstrip("\n") + "\n    License: "
                      "source/third_party/externals/zlib/LICENSE\n", text)
        self.assertNotIn(str(self.tmp), text)

    def test_notice_missing_from_every_packed_text_fails(self):
        manifest = self.packed()
        self.assertEqual(licenses.check(self.archive, manifest, self.roots), [])
        with zipfile.ZipFile(self.archive) as bundle:
            text = bundle.read(NOTICES)
        for line in (b"Copyright 2026 Valve Corporation\n", b" * Each contributor grants a patent license.\n"):
            self.assertIn(line, text)
            self.rewrite(manifest, {NOTICES: text.replace(line, b"")})
            problems = licenses.check(self.archive, manifest, self.roots)
            self.assertEqual(sum(problem.startswith("no packed text contains 'Copyright 20")
                                 for problem in problems), 1, problems)

    def test_notices_are_read_whole(self):
        for text, expected in (
                ("/* Copyright (C) 1996-2026 by\n * David Turner, Robert Wilhelm, and\n * Werner Lemberg.\n *\n */",
                 ["Copyright (C) 1996-2026 by David Turner, Robert Wilhelm, and Werner Lemberg."]),
                ("// Copyright 2001-2015\n// Francesco\n// Permission", ["Copyright 2001-2015 Francesco"]),
                ("//  Copyright (2022) Technology\n//      Solutions\n//\n", ["Copyright (2022) Technology Solutions"]),
                ('  "Copyright (C) 2015 Intel Corporation\\n" \\\n  "x"\n', ["Copyright (C) 2015 Intel Corporation"]),
                ('// Copyright (c) 2019, "WebGPU native" developers\n', ['Copyright (c) 2019, "WebGPU native" developers']),
                ("top->copyright = 1;\n/* copyright notice in zlib.h */", []),
                (' * in "How to Optimize for the Pentium Processors", Copyright (c) 1996,\n * 1997', [])):
            self.assertEqual(licenses.copyright_lines(text.encode()), expected)

    def test_patch_of_unlicensed_or_unnamed_files_is_a_gap(self):
        manifest = self.manifest()
        self.rewrite(manifest, {PATCH: b"no files\n"})
        self.assertEqual(self.manifest()["gaps"], [{"kind": "patch-without-files", "path": PATCH}])
        self.rewrite(manifest, {PATCH: b"--- a/core.c\n"})
        (self.src / "LICENSE").unlink()
        self.assertIn({"kind": "patched-file-without-license", "path": f"{PATCH}: core.c"},
                      self.manifest()["gaps"])

    def test_final_manifest_records_an_unresolved_reference(self):
        self.packed()
        (self.src / "third_party/externals/zlib/README.ijg").unlink()
        gaps = self.manifest()["gaps"]
        self.assertIn({"kind": "license-reference-unresolved",
                       "path": f"license {ZLIB_ID} refers to {README_ID}, which is not a file in its checkout"},
                      gaps)

    def test_packing_is_deterministic(self):
        before = self.archive.read_bytes()
        self.packed()
        first = self.archive.read_bytes()
        self.archive.write_bytes(before)
        self.packed()
        self.assertEqual(self.archive.read_bytes(), first)

    def test_unpacked_archive_fails(self):
        manifest = self.manifest()
        self.assertProblem(manifest, f"there are no license files under {licenses.LICENSE_DIR}")
        self.assertProblem(manifest, f"the license index {licenses.INDEX} is missing")
        self.assertProblem(manifest, "the manifest cannot be indexed: ValueError('the manifest has no "
                                     f"entry for {README_ID}, which license {ZLIB_ID} refers to')")

    def test_missing_license_text_fails(self):
        manifest = self.packed()
        self.rewrite(manifest, {ZLIB: None})
        self.assertProblem(manifest, "no license text for source:third_party/externals/zlib/LICENSE")
        self.assertIn(f"the index names {ZLIB}, which the archive does not contain",
                      licenses.check(self.archive))

    def test_altered_license_text_fails(self):
        manifest = self.packed()
        self.rewrite(manifest, {ZLIB: b"other\n"})
        self.assertProblem(manifest, "license text for source:third_party/externals/zlib/LICENSE "
                                     "differs from the manifest's sha256")
        self.assertIn(f"{ZLIB} does not match the sha256 in the index", licenses.check(self.archive))

    def test_missing_index_fails(self):
        manifest = self.packed()
        self.rewrite(manifest, {licenses.INDEX: None})
        self.assertProblem(manifest, f"the license index {licenses.INDEX} is missing")

    def test_disagreeing_index_fails(self):
        manifest = self.packed()
        index = self.index()
        index["licenses"][0]["component"] = "something else"
        self.rewrite(manifest, {licenses.INDEX: json.dumps(index).encode()})
        self.assertEqual(licenses.check(self.archive, manifest),
                         ["the license index disagrees with the manifest"])

    def test_unreadable_index_fails(self):
        manifest = self.packed()
        self.rewrite(manifest, {licenses.INDEX: b"{"})
        self.assertProblem(manifest, f"the license index {licenses.INDEX} is not readable")

    def test_content_the_index_does_not_cover_fails(self):
        manifest = self.packed()
        extra = licenses.LICENSE_DIR + "source/extra"
        self.rewrite(manifest, {"build/include/new.h": b"new\n", extra: b"x", "build/include/core.h": None})
        problems = licenses.check(self.archive)
        self.assertIn("the index names no license for build/include/new.h", problems)
        self.assertIn("the index covers build/include/core.h, which the archive does not contain", problems)
        self.assertIn(f"{extra} is not in the license index", problems)

    def test_duplicate_member_fails(self):
        manifest = self.packed()
        with warnings.catch_warnings(), zipfile.ZipFile(self.archive, "a") as bundle:
            warnings.simplefilter("ignore")
            bundle.writestr(ZLIB, b"BSD\n")
        self.assertProblem(manifest, "archive has duplicate member names")

    def test_manifest_of_another_archive_fails(self):
        manifest = self.packed()
        manifest["archive"]["sha256"] = hashlib.sha256(b"another").hexdigest()
        self.assertEqual(licenses.check(self.archive, manifest),
                         ["the manifest does not belong to this archive"])
        with tempfile.NamedTemporaryFile("w", suffix=".json") as record:
            json.dump(manifest, record)
            record.flush()
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(licenses.main(["check", str(self.archive), "--manifest", record.name]), 1)
        self.assertIn("does not belong to this archive", errors.getvalue())

    def test_license_member_the_build_does_not_name_is_a_gap(self):
        self.packed()
        with zipfile.ZipFile(self.archive, "a") as bundle:
            bundle.writestr(licenses.LICENSE_DIR + "source/invented", b"text")
        self.assertEqual([gap["kind"] for gap in self.manifest()["gaps"]], ["license-text-unmatched"])

    def test_pack_refuses_bad_input(self):
        draft = self.manifest()
        (self.src / "LICENSE").write_text("changed\n")
        with self.assertRaisesRegex(ValueError, "differs from the manifest"):
            licenses.pack(self.archive, draft, self.roots)
        (self.src / "LICENSE").write_text("BSD\n")
        licenses.pack(self.archive, draft, self.roots)
        with self.assertRaisesRegex(ValueError, "of this exact archive"):
            licenses.pack(self.archive, draft, self.roots)
        with self.assertRaisesRegex(ValueError, "already has files"):
            licenses.pack(self.archive, self.manifest(), self.roots)
        with self.assertRaisesRegex(ValueError, "not a relative path"):
            licenses.member_path("source:../x")


class WorkflowTest(unittest.TestCase):
    def test_graphite_cell_packs_before_and_checks_after_the_last_zip_step(self):
        jobs = yaml.safe_load((REPO / ".github/workflows/build-skia.yml").read_text())["jobs"]
        steps = jobs["build-skia"]["steps"]
        names = [step.get("name") for step in steps]
        pack = names.index("Add license texts to the Graphite WebGPU archive")
        check = names.index("Check the license texts in the Graphite WebGPU archive")
        zips = [index for index, step in enumerate(steps)
                if "zip -r" in step.get("run", "") or "archive_licenses.py pack" in step.get("run", "")]
        self.assertEqual(max(zips), pack)
        self.assertIn('--toolchain-root "$source_root/third_party/externals/emsdk/upstream"\n',
                      steps[pack]["run"].partition("archive_licenses.py pack")[2])
        self.assertLess(pack, names.index("Verify Graphite WebGPU slice"))
        self.assertLess(names.index("Write and prove Wasm legal manifest and toolchain receipt"), check)
        self.assertLess(check, names.index("Upload artifact"))
        self.assertIn("matrix.variant == 'graphite-webgpu'", steps[check]["if"])
        self.assertIn("archive_licenses.py check", steps[check]["run"])
        for option in ("--source-root", "--out-dir", "--toolchain-root"):
            self.assertIn(option, steps[check]["run"])

    def test_release_checks_the_archive_before_publishing(self):
        jobs = yaml.safe_load((REPO / ".github/workflows/build-skia.yml").read_text())["jobs"]
        steps = jobs["create-release"]["steps"]
        names = [step.get("name") for step in steps]
        check = names.index("Require license texts in the Graphite WebGPU archive")
        self.assertIn("archive_licenses.py check", steps[check]["run"])
        self.assertLess(check, names.index("Guard published assets"))
        self.assertLess(check, names.index("Create release from verified artifacts"))

    def test_the_release_step_fails_without_its_archive_or_manifest(self):
        jobs = yaml.safe_load((REPO / ".github/workflows/build-skia.yml").read_text())["jobs"]
        script = next(step for step in jobs["create-release"]["steps"]
                      if step.get("name") == "Require license texts in the Graphite WebGPU archive")["run"]
        scalar = "skia-build-wasm-wasm32-graphite-webgpu-release"
        vector = "skia-build-wasm-wasm32-graphite-webgpu-simd-release"

        def run(milestone, names, broken=None, archives=1, manifests=1):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for name in names:
                    records = root / name / "provenance-assets"
                    records.mkdir(parents=True)
                    for n in range(archives if name == broken else 1):
                        (root / name / (f"{name}.zip" if n == 0 else "extra.zip")).touch()
                    for n in range(manifests if name == broken else 1):
                        (records / f"{name}.legal-manifest.sha256-{n}.json").touch()
                (root / "src/tools").mkdir(parents=True)
                (root / "src/tools/archive_licenses.py").write_text(
                    "from pathlib import Path\nimport sys\n"
                    "_, cmd, archive, flag, manifest = sys.argv\n"
                    "name = Path(archive).stem\n"
                    "assert (cmd, flag) == ('check', '--manifest')\n"
                    "assert Path(archive).is_file() and Path(manifest).is_file()\n"
                    "assert Path(manifest).name == name + '.legal-manifest.sha256-0.json'\n"
                    "print(name)\n")
                done = subprocess.run(["bash", "-c", script], cwd=root, capture_output=True, text=True,
                                      env={**os.environ, "MILESTONE": milestone})
                return done.returncode, done.stdout.splitlines()

        names = [scalar, vector]
        self.assertEqual(run("161", names), (0, names))
        for broken in names:
            for field in ("archives", "manifests"):
                for count in (0, 2):
                    with self.subTest(broken=broken, field=field, count=count):
                        rc, output = run("161", names, broken, **{field: count})
                        self.assertNotEqual(rc, 0)
                        self.assertNotIn(broken, output)
        self.assertNotEqual(run("", [])[0], 0)
        self.assertEqual(run("160", []), (0, []))
        self.assertEqual(run("160", [scalar]), (0, [scalar]))


if __name__ == "__main__":
    unittest.main()
