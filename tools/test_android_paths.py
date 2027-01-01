#!/usr/bin/env python3
"""Exercise Android compiler maps and the pre-publication ZIP check."""

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import check_android_paths as check
from test_native_provenance import elf, gnu_ar

spec = importlib.util.spec_from_file_location("builder", check.ROOT / "build-skia.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)

ANDROID_ACTION = '''  if (is_android) {
    args += [
      "--android_ndk_path=" + ndk,
      "--android_platform=android-" + ndk_api,
    ]
  }
'''


class AndroidPaths(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ndk = self.root / "ndk"
        self.ndk.mkdir()
        (self.ndk / "source.properties").write_text("Pkg.Revision = 30.0.14904198-beta1\n")
        self.build = builder.SkiaBuildScript()
        self.build.platform = "android"

    def test_both_cells_forward_maps_to_dawn_and_redact_summary(self):
        src, out = self.root / "src", self.root / "out"
        action = src / "third_party/dawn/BUILD.gn"
        action.parent.mkdir(parents=True)
        action.write_text(ANDROID_ACTION)
        alias = self.root / "alias"
        alias.symlink_to(self.ndk, target_is_directory=True)
        with patch.object(builder, "SKIA_SRC_DIR", src), patch.object(builder, "TMP_DIR", out), \
                patch.dict(os.environ, ANDROID_NDK_HOME=str(alias)), \
                patch.object(builder.subprocess, "run") as run, patch.object(builder, "colored_print"):
            for abi in ("arm64-v8a", "x86_64"):
                self.build.generate_gn_args(abi)
                gn = run.call_args.args[0][-1]
                flags = json.loads(gn.split("extra_cflags = ")[1].splitlines()[0])
                for root, label in ((src, "skia"), (out, "out"), (alias, "ndk"), (self.ndk, "ndk")):
                    for kind in ("file", "macro"):
                        self.assertIn(f"-f{kind}-prefix-map={root}={label}", flags)
                summary = self.build.generate_gn_args_summary(abi)
                self.assertNotIn(str(self.root), summary)
                self.assertIn("-fmacro-prefix-map=$ANDROID_NDK_HOME=ndk", summary)
                self.assertIn("-ffile-prefix-map=$TMP_DIR=out", summary)
        text = action.read_text()
        # extra_cflags is local to gn/skia/BUILD.gn. Dawn has no such variable.
        self.assertNotIn("extra_cflags", text)
        forwarded = [json.loads(line.strip().removesuffix(",")) for line in text.splitlines()
                     if line.strip().startswith('"--cxx_flags=')]
        self.assertEqual(forwarded, ["--cxx_flags=" + flag for flag in flags])
        self.assertIn('"--android_platform=android-" + ndk_api', text)

    def test_changed_or_ambiguous_dawn_action_stops_generation(self):
        path = self.root / "BUILD.gn"
        for text in ("", ANDROID_ACTION * 2):
            path.write_text(text)
            with self.assertRaisesRegex(ValueError, "unique Android"):
                builder.forward_android_dawn_flags(path, str(self.ndk))

    def archive(self, abi, *, missing="", member="", extra=b""):
        path = self.root / f"skia-build-android-{abi}-gpu-release.zip"
        lib = self.build.get_lib_dir("android", abi).relative_to(check.ROOT)
        obj = elf(183 if abi == "arm64-v8a" else 62, ["clang"])
        with zipfile.ZipFile(path, "w") as archive:
            for name in builder.LIBS["android"] + builder.GPU_LIBS["android"]:
                if name != missing:
                    data = gnu_ar([("test.o", obj + (extra if name == member else b""))])
                    archive.writestr(str(lib / "Release" / name), data)
            if missing != "gn_args.txt":
                archive.writestr(str(lib / "gn_args.txt"), self.build.generate_gn_args_summary(abi))
            archive.writestr("build/include/public.h", '#include "include/private/header.h"')
        return path

    def test_both_clean_zips_pass_and_missing_inputs_fail(self):
        for abi in ("arm64-v8a", "x86_64"):
            check.check_archive(self.archive(abi), self.ndk)
            for missing in ("libskia.a", "libdawn_combined.a", "gn_args.txt"):
                with self.assertRaisesRegex(ValueError, "missing"):
                    check.check_archive(self.archive(abi, missing=missing), self.ndk)
        with self.assertRaises(FileNotFoundError):
            check.check_archive(self.root / "missing" / "skia-build-android-arm64-v8a-gpu-release.zip", self.ndk)

    def test_raw_debug_and_literal_paths_fail_before_stripping(self):
        for member in ("libdawn_combined.a", "libskia.a"):
            for leak in (b"/home/runner/work/repo/build/src/skia/foo.cpp",
                         b"/home/runner/work/repo/build/tmp/cmake_dawn/gen/foo.cpp",
                         b"/private/var/build", b"/Users/user/src", b"/tmp/build", b"/var/folders/x",
                         b"/opt/custom-ndk/sysroot/header", b"/mnt/custom-workspace/src"):
                with self.subTest(member=member, leak=leak), \
                        patch.dict(os.environ, GITHUB_WORKSPACE="/mnt/custom-workspace"), \
                        self.assertRaisesRegex(ValueError, "builder path"):
                    path = self.archive("x86_64", member=member, extra=b"\0" + leak)
                    check.check_archive(path, Path("/opt/custom-ndk"))

    def test_leaks_outside_libraries_and_unexpected_libraries_fail(self):
        for name, data in (("build/include/generated.h", b"/home/runner/work/src"),
                           ("/tmp/generated.h", b"header"), ("build/libextra.a", b"!<arch>")):
            path = self.archive("arm64-v8a")
            with zipfile.ZipFile(path, "a") as archive:
                archive.writestr(name, data)
            with self.assertRaises(ValueError):
                check.check_archive(path, self.ndk)

    def test_workflow_checks_the_packaged_zip_before_provenance(self):
        workflow = (check.ROOT / ".github/workflows/build-skia.yml").read_text()
        command = 'python3 tools/check_android_paths.py "${{ steps.archive.outputs.name }}.zip" --ndk "$ANDROID_NDK_HOME"'
        start = workflow.index("- name: Check Android archive links")
        step = workflow[start:workflow.index("\n      - name:", start + 1)]
        self.assertIn("matrix.platform == 'android' && !inputs.test_mode", step)
        self.assertIn(command, step)
        self.assertLess(workflow.index("- name: Package binaries"), start)
        self.assertLess(start, workflow.index("- name: Write Android legal manifest"))


if __name__ == "__main__":
    unittest.main()
