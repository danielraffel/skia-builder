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

import require_wasm_archives
from check_attestation_bundle import BUNDLE_RE, sha256_file

from check_release_coverage import WORKFLOW, archive_name, find_release_files_block
from test_attest_subjects import listing_script

spec = importlib.util.spec_from_file_location("build_skia", WORKFLOW.parents[2] / "build-skia.py")
build_skia = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_skia)


class BuildConfigurationTests(unittest.TestCase):
    def test_windows_arm64_dependency_sync_skips_emsdk(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(build_skia, "SKIA_SRC_DIR", Path(tmp)), \
                    patch.object(build_skia.sys, "platform", "win32"), \
                    patch("platform.machine", return_value="ARM64"), \
                    patch.object(build_skia.subprocess, "run") as run, \
                    patch.dict(os.environ, {}, clear=False):
                build_skia.SkiaBuildScript().sync_deps()
                self.assertEqual(os.environ["GIT_SYNC_DEPS_SKIP_EMSDK"], "1")
                self.assertEqual(run.call_args.args[0][-1], "tools/git-sync-deps")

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
                    self.assertIn('target_cpu = "wasm"\n', gn_args.replace("        ", ""))
                    self.assertNotIn("wasm32\"", gn_args)
                    self.assertEqual("skia_wasm_simd = true" in gn_args, variant == "gpu-simd")
                    self.assertIn("skia_use_webgl = true", gn_args)
                    self.assertIn("skia_enable_skottie = true", gn_args)
                    self.assertNotIn("skia_enable_skottie = false", gn_args)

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
                env={**os.environ, "TEST_MODE": "false", "MILESTONE": "160", "PLATFORMS": "all",
                     "GITHUB_OUTPUT": str(work / "output"),
                     "GITHUB_STEP_SUMMARY": str(work / "summary")}, capture_output=True,
            )
            self.assertEqual(set((work / "cells.txt").read_text().split()), {scalar, simd})
            subjects = (work / "subjects.sha256").read_text().splitlines()
            self.assertEqual({line.split()[1] for line in subjects}, {f"{scalar}.zip", f"{simd}.zip"})


def write_bundle(directory, name, subjects):
    import base64, hashlib
    statement = {"subject": [{"name": n, "digest": {"sha256": d}} for n, d in subjects.items()]}
    bundle = json.dumps({"dsseEnvelope": {
        "payloadType": "application/vnd.in-toto+json", "signatures": [{"sig": "x"}],
        "payload": base64.b64encode(json.dumps(statement).encode()).decode()}}).encode()
    path = directory / f"{name}.provenance-attestation.sha256-{hashlib.sha256(bundle).hexdigest()}.sigstore.json"
    path.write_bytes(bundle)
    return path


class WasmPublicationGateTests(unittest.TestCase):
    NAMES = (require_wasm_archives.SCALAR, require_wasm_archives.SIMD)

    def stage(self, root, names, bundles):
        attestation = root / "att"
        attestation.mkdir(exist_ok=True)
        for name in names:
            (root / name).mkdir()
            (root / name / f"{name}.zip").write_bytes(name.encode())
        for name in bundles:
            digest = sha256_file(root / name / f"{name}.zip") if (root / name).exists() else "0" * 64
            write_bundle(attestation, name, {f"{name}.zip": digest})
        return attestation

    def run_gate(self, milestone, root, attestation):
        return require_wasm_archives.problems(milestone, root, attestation)

    def test_m160_requires_both_archives_and_bundles(self):
        for names, bundles, ok in (
            (self.NAMES, self.NAMES, True),
            (self.NAMES[:1], self.NAMES[:1], False),   # SIMD ZIP missing
            (self.NAMES, self.NAMES[:1], False),       # SIMD bundle missing
            (self.NAMES[1:], self.NAMES[1:], False),   # scalar ZIP missing
        ):
            with self.subTest(names=names, bundles=bundles), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                attestation = self.stage(root, names, bundles)
                self.assertEqual(not self.run_gate(160, root, attestation), ok)

    def test_a_bundle_for_other_bytes_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attestation = self.stage(root, self.NAMES, self.NAMES[:1])
            write_bundle(attestation, self.NAMES[1], {f"{self.NAMES[1]}.zip": "0" * 64})
            self.assertTrue(any("does not attest" in p for p in self.run_gate(160, root, attestation)))

    def test_older_milestones_accept_the_scalar_only_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attestation = self.stage(root, self.NAMES[:1], self.NAMES[:1])
            self.assertEqual(self.run_gate(158, root, attestation), [])
            self.assertTrue(self.run_gate(160, root, attestation))

    def test_workflow_gates_attest_and_release_on_the_wasm_set(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        attest = workflow["jobs"]["attest-native"]
        self.assertIn("resolve-skia", attest["needs"])
        self.assertIn("M$MILESTONE requires", listing_script("attest-native"))
        steps = workflow["jobs"]["create-release"]["steps"]
        gate = next(i for i, s in enumerate(steps) if "require_wasm_archives.py" in s.get("run", ""))
        publish = next(i for i, s in enumerate(steps) if s.get("uses", "").startswith("softprops/"))
        guard = next(i for i, s in enumerate(steps) if s.get("name") == "Guard published assets")
        self.assertLess(gate, guard)
        self.assertLess(gate, publish)

    def test_each_wasm_build_links_and_runs_a_skottie_consumer_before_upload(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        steps = workflow["jobs"]["build-skia"]["steps"]
        names = [s.get("name") for s in steps]
        check = steps[names.index("Link and run a Skottie consumer from the Wasm archive")]
        self.assertIn("check_wasm_package.py", check["run"])
        self.assertIn("matrix.platform == 'wasm'", check["if"])
        self.assertLess(names.index("Package binaries"), steps.index(check))
        self.assertLess(steps.index(check), names.index("Upload artifact"))

    def test_attest_listing_refuses_a_missing_simd_archive_at_m160(self):
        for milestone, platforms, ok in (("160", "all", False), ("158", "all", True), ("160", "wasm", True)):
            with self.subTest(milestone=milestone, platforms=platforms), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                cell = work / "cells" / self.NAMES[0]
                cell.mkdir(parents=True)
                (cell / f"{self.NAMES[0]}.zip").write_bytes(b"x")
                result = subprocess.run(
                    ["bash", "-e", "-c", listing_script("attest-native")], cwd=work, capture_output=True,
                    env={**os.environ, "TEST_MODE": "false", "MILESTONE": milestone, "PLATFORMS": platforms,
                         "GITHUB_OUTPUT": str(work / "output"), "GITHUB_STEP_SUMMARY": str(work / "summary")},
                )
                self.assertEqual(result.returncode == 0, ok, result.stderr)


if __name__ == "__main__":
    unittest.main()
