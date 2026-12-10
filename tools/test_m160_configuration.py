#!/usr/bin/env python3
"""Exercise the build and workflow configuration without compiling Skia."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

from check_release_coverage import WORKFLOW, archive_name, find_release_files_block
from test_attest_subjects import listing_script

spec = importlib.util.spec_from_file_location("build_skia", WORKFLOW.parents[2] / "build-skia.py")
build_skia = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_skia)


class BuildConfigurationTests(unittest.TestCase):
    def test_builds_package_the_same_packed_422_config_used_to_compile(self):
        cases = [
            ("mac", "gpu", 160), ("ios", "gpu", 160), ("visionos", "gpu", 160),
            ("win", "gpu", 160), ("linux", "gpu", 160), ("android", "gpu", 160),
            ("wasm", "gpu", 160), ("wasm", "gpu-simd", 160),
            ("mac", "gpu", 158), ("linux", "cpu", 158), ("linux", "cpu", 160),
        ]
        for platform, variant, milestone in cases:
            with self.subTest(platform=platform, variant=variant, milestone=milestone), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                version = root / "include/core/SkMilestone.h"
                version.parent.mkdir(parents=True)
                version.write_text(f"#define SK_MILESTONE {milestone}\n")
                header = root / "include/config/SkUserConfig.h"
                header.parent.mkdir()
                original = "#ifndef SkUserConfig_DEFINED\n#define SkUserConfig_DEFINED\n#endif\n"
                header.write_text(original)
                script = build_skia.SkiaBuildScript()
                argv = ["build-skia.py", platform, "-variant", variant]
                if platform == "mac":
                    argv += ["-archs", "arm64"]

                def check_compile_config(arch):
                    self.assertEqual(
                        "#define SK_ENABLE_YUVA_PACKED_422" in header.read_text(),
                        milestone == 160,
                    )

                def no_op(*args):
                    pass

                stages = dict.fromkeys(
                    ("setup_depot_tools", "setup_skia_repo", "setup_gn_for_windows_arm64",
                     "stabilize_windows_arm64_dep_sync", "sync_deps", "apply_patches", "build_skia",
                     "move_libs", "package_generated_dawn_headers", "package_icu_data",
                     "write_gn_args_summary"), no_op,
                )
                stages["generate_gn_args"] = check_compile_config
                with (patch.object(build_skia, "SKIA_SRC_DIR", root),
                      patch.object(build_skia, "BASE_DIR", root / "package"),
                      patch.multiple(script, **stages),
                      patch.object(sys, "argv", argv)):
                    script.run()
                    script.configure_skia()
                built = header.read_text()
                self.assertEqual((root / "package/include/include/config/SkUserConfig.h").read_text(), built)
                if milestone == 160:
                    macro = "SK_ENABLE_YUVA_PACKED_422"
                    self.assertEqual(built, original.replace(
                        "#define SkUserConfig_DEFINED\n",
                        f"#define SkUserConfig_DEFINED\n#ifndef {macro}\n#define {macro} 1\n#endif\n",
                    ))
                else:
                    self.assertEqual(built, original)

    def test_cpu_build_preserves_gpu_packed_422_in_shared_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            include = root / "source/include"
            (include / "core").mkdir(parents=True)
            (include / "core/SkMilestone.h").write_text("#define SK_MILESTONE 160\n")
            (include / "config").mkdir()
            header = include / "config/SkUserConfig.h"
            original = "#ifndef SkUserConfig_DEFINED\n#define SkUserConfig_DEFINED\n#endif\n"
            dest = root / "build/include"
            packaged = dest / "include/config/SkUserConfig.h"
            with patch.object(build_skia, "SKIA_SRC_DIR", root / "source"):
                script = build_skia.SkiaBuildScript()
                for variant in ("gpu", "cpu"):
                    header.write_text(original)
                    script.variant = variant
                    script.configure_skia()
                    script.package_headers(dest)
                    if variant == "gpu":
                        gpu_header = packaged.read_bytes()
                    else:
                        self.assertEqual(packaged.read_bytes(), gpu_header)
            self.assertIn(b"#define SK_ENABLE_YUVA_PACKED_422", gpu_header)

    def test_wasm_variants_build_and_package_skottie_dependencies(self):
        for variant in ("gpu", "gpu-simd"):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                script = build_skia.SkiaBuildScript()
                with patch.object(sys, "argv", ["build-skia.py", "wasm", "-variant", variant]):
                    script.parse_arguments()
                targets = ("libskottie.wasm.a", "libjsonreader.wasm.a", "libskresources.wasm.a")
                with (patch.object(build_skia, "BASE_DIR", root / "build"),
                      patch.object(build_skia, "TMP_DIR", root / "tmp")):
                    with patch.object(build_skia.subprocess, "run") as run:
                        script.build_skia("wasm32")
                    args = run.call_args.args[0]
                    with self.subTest(check="ninja targets"):
                        for name in targets:
                            self.assertIn(name, args[3:])
                    output_dir = Path(args[2])
                    output_dir.mkdir(parents=True)
                    for name in targets:
                        (output_dir / name).write_text(name)
                    script.move_libs("wasm32")
                    with self.subTest(check="packaged archives"):
                        for name in targets:
                            archive = script.get_lib_dir("wasm") / "Release" / name.replace(".wasm.a", ".a")
                            self.assertTrue(archive.is_file(), name)
                            self.assertEqual(archive.read_text(), name)

    def test_simd_is_wasm_only_and_uses_a_separate_gn_and_package_path(self):
        script = build_skia.SkiaBuildScript()
        with patch.object(sys, "argv", ["build-skia.py", "linux", "-variant", "gpu-simd"]):
            with self.assertRaises(SystemExit):
                script.parse_arguments()
        for variant in ("gpu", "gpu-simd"):
            with self.subTest(variant=variant):
                with patch.object(sys, "argv", ["build-skia.py", "wasm", "-variant", variant]):
                    script.parse_arguments()
                with patch.object(build_skia.subprocess, "run") as run:
                    script.generate_gn_args("wasm32")
                args = run.call_args.args[0]
                self.assertEqual(Path(args[2]).name, f"wasm_Release_wasm32_{variant}")
                self.assertEqual(script.get_lib_dir("wasm").parent.name, f"wasm-{variant}")
                for gn_args in (args[3], script.generate_gn_args_summary("wasm32")):
                    self.assertEqual("skia_wasm_simd = true" in gn_args, variant == "gpu-simd")
                    self.assertIn("skia_use_webgl = true", gn_args)

    def test_simd_rejects_older_skia_revisions_before_compiling(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            version = root / "include/core/SkMilestone.h"
            version.parent.mkdir(parents=True)
            version.write_text("#define SK_MILESTONE 158\n")
            script = build_skia.SkiaBuildScript()
            script.platform, script.variant = "wasm", "gpu-simd"
            with patch.object(build_skia, "SKIA_SRC_DIR", root):
                with self.assertRaisesRegex(SystemExit, "requires Skia M160"):
                    script.configure_skia()


class WorkflowConfigurationTests(unittest.TestCase):
    def test_m160_adds_a_published_simd_cell_beside_scalar(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        selector = next(step["run"] for step in workflow["jobs"]["select-matrix"]["steps"]
                        if step.get("id") == "select")
        selections = {}
        for milestone, platforms in (("158", "all"), ("160", "all"), ("160", "wasm")):
            with tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "out"
                subprocess.run(
                    ["bash", "-e", "-c", selector], check=True, cwd=WORKFLOW.parents[2],
                    env={**os.environ, "MILESTONE": milestone, "PLATFORMS": platforms,
                         "GITHUB_OUTPUT": str(output)}, capture_output=True,
                )
                cells = json.loads(output.read_text().removeprefix("matrix="))["include"]
                selections[milestone, platforms] = {archive_name(cell) for cell in cells}
        scalar = "skia-build-wasm-wasm32-gpu-release"
        simd = "skia-build-wasm-wasm32-gpu-simd-release"
        self.assertIn(scalar, selections["158", "all"])
        self.assertEqual(selections["160", "all"], selections["158", "all"] | {simd})
        self.assertEqual(selections["160", "wasm"], {scalar, simd})
        files = find_release_files_block(workflow).splitlines()
        for name in (scalar, simd):
            self.assertIn(f"./{name}/{name}.zip", files)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            for name in (scalar, simd):
                cell = work / "cells" / name
                cell.mkdir(parents=True)
                (cell / f"{name}.zip").write_bytes(name.encode())
            subprocess.run(
                ["bash", "-e", "-c", listing_script("attest-native")], check=True, cwd=work,
                env={**os.environ, "TEST_MODE": "false", "GITHUB_OUTPUT": str(work / "output"),
                     "GITHUB_STEP_SUMMARY": str(work / "summary")}, capture_output=True,
            )
            self.assertEqual(set((work / "cells.txt").read_text().split()), {scalar, simd})
            subjects = (work / "subjects.sha256").read_text().splitlines()
            self.assertEqual({line.split()[1] for line in subjects}, {f"{scalar}.zip", f"{simd}.zip"})


if __name__ == "__main__":
    unittest.main()
