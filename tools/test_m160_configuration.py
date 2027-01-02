#!/usr/bin/env python3
"""Exercise the build and workflow configuration without compiling Skia."""

import importlib.util
import json
import os
import re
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
                dawn = root / "third_party/dawn/BUILD.gn"
                dawn.parent.mkdir(parents=True)
                dawn.write_text('  args = [\n    "--build_dir=cmake_dawn",\n  ]\n')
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
                    self.assertEqual("--cxx_flags=-funwind-tables" in dawn.read_text(),
                                     platform in ("mac", "ios", "visionos", "linux") and variant == "gpu")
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

    def test_graphite_simd_is_distinct_and_keeps_the_graphite_backend(self):
        script = build_skia.SkiaBuildScript()
        variant = "graphite-webgpu-simd"
        with patch.object(sys, "argv", ["build-skia.py", "linux", "-variant", variant]):
            with self.assertRaises(SystemExit):
                script.parse_arguments()
        with patch.object(sys, "argv", ["build-skia.py", "wasm", "-variant", variant]):
            script.parse_arguments()
        with patch.object(build_skia.subprocess, "run") as run:
            script.generate_gn_args("wasm32")
        args = run.call_args.args[0]
        self.assertEqual(Path(args[2]).name, "wasm_Release_wasm32_" + variant)
        self.assertEqual(script.get_lib_dir("wasm").parent.name, "wasm-" + variant)
        for text in (args[3], script.generate_gn_args_summary("wasm32")):
            self.assertIn("skia_use_emdawnwebgpu = true", text)
            self.assertIn("skia_wasm_simd = true", text)
            self.assertIn("skia_enable_skottie = true", text)
            self.assertIn("skia_enable_graphite = true", text)
            self.assertIn("-sSUPPORT_LONGJMP=emscripten", text)
            self.assertIn("-fexceptions", text)
            self.assertEqual(re.findall(r"skia_use_gl = (true|false)", text)[-1], "false")

    def test_graphite_gn_summary_assigns_extra_flags_once(self):
        script = build_skia.SkiaBuildScript()
        script.platform, script.variant = "wasm", "graphite-webgpu"
        summary = script.generate_gn_args_summary("wasm32")
        self.assertEqual(summary.count("extra_cflags = "), 1)
        self.assertEqual(summary.count("extra_cflags_cc = "), 1)
        values = {
            line.split(" = ", 1)[0]: line.split(" = ", 1)[1]
            for line in summary.splitlines() if " = " in line and not line.startswith("For ")
        }
        script.variant = "gpu"
        webgl = script.generate_gn_args_summary("wasm32")
        for key in ("skia_enable_skottie", "skia_enable_skparagraph", "skia_enable_svg", "skia_use_expat",
                    "skia_use_freetype_woff2", "skia_use_harfbuzz", "skia_use_icu", "skia_use_client_icu",
                    "skia_use_libgrapheme"):
            with self.subTest(key=key):
                expected = "false" if key in ("skia_use_client_icu", "skia_use_libgrapheme") else "true"
                self.assertEqual(values[key], expected)
                # GN keeps the last assignment.
                self.assertEqual(re.findall(rf"(?m)^{key} = (\S+)$", webgl)[-1], expected)

    def test_graphite_exception_abi_matches_both_consumers(self):
        script = build_skia.SkiaBuildScript()
        script.platform, script.variant = "wasm", "graphite-webgpu"
        with patch.object(build_skia.subprocess, "run") as run:
            script.generate_gn_args("wasm32")
        for args in (run.call_args.args[0][-1], script.generate_gn_args_summary("wasm32")):
            self.assertIn('extra_cflags = ["-sSUPPORT_LONGJMP=emscripten"]', args)
            self.assertIn('extra_cflags_cc = ["-fexceptions", "-fno-rtti"]', args)
        smoke = WORKFLOW.read_text().split("- name: Build Graphite WebGPU C++ smoke consumer")[1]
        picture = (WORKFLOW.parents[2] / "tools/build_graphite_picture.sh").read_text()
        for command in (smoke.split("- name:", 1)[0], picture):
            self.assertIn("-fexceptions", command)
            self.assertIn("-sSUPPORT_LONGJMP=emscripten", command)
            self.assertNotRegex(command, r"-f(no-|wasm-)exceptions|SUPPORT_LONGJMP=wasm")

    def test_emdawn_port_is_enabled_only_for_wasm_graphite(self):
        for platform, variant in (("wasm", "graphite-webgpu"), ("wasm", "gpu"),
                                  ("wasm", "gpu-simd"), ("linux", "gpu")):
            with self.subTest(platform=platform, variant=variant):
                script = build_skia.SkiaBuildScript()
                script.platform, script.variant = platform, variant
                arch = "wasm32" if platform == "wasm" else "x64"
                with patch.object(build_skia.subprocess, "run") as run:
                    script.generate_gn_args(arch)
                for args in (run.call_args.args[0][-1], script.generate_gn_args_summary(arch)):
                    self.assertEqual(
                        "skia_use_emdawnwebgpu = true" in args, variant == "graphite-webgpu")
                    self.assertNotIn("is_canvaskit = true", args)

    def test_graphite_builds_the_same_libraries_as_webgl(self):
        targets = {}
        for variant in ("gpu", "graphite-webgpu"):
            script = build_skia.SkiaBuildScript()
            script.platform, script.variant = "wasm", variant
            with patch.object(build_skia, "TMP_DIR", Path("build/tmp")), \
                    patch.object(build_skia.subprocess, "run") as run:
                script.build_skia("wasm32")
            targets[variant] = run.call_args.args[0][3:]
        self.assertEqual(targets["graphite-webgpu"], targets["gpu"])
        self.assertIn("libskparagraph.wasm.a", targets["graphite-webgpu"])


class WorkflowConfigurationTests(unittest.TestCase):
    def test_m160_adds_a_published_simd_cell_beside_scalar(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        selector = next(step["run"] for step in workflow["jobs"]["select-matrix"]["steps"]
                        if step.get("id") == "select")
        selections = {}
        for milestone, platforms in (("158", "all"), ("159", "all"), ("160", "all"),
                                     ("160", "wasm"), ("162", "all"),
                                     ("161", "wasm-wasm32-graphite-webgpu"),
                                     ("161", "all"), ("161", "wasm"), ("161", "wasm-wasm32"),
                                     ("161", "wasm-wasm32-graphite-webgpu-simd")):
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
        self.assertEqual({n for n in selections["158", "all"] if n.startswith("skia-build-wasm-")}, {scalar})
        self.assertEqual(selections["159", "all"], selections["158", "all"])
        self.assertEqual(selections["160", "all"], selections["158", "all"] | {simd})
        self.assertEqual(selections["160", "wasm"], {scalar, simd})
        self.assertEqual(selections["161", "wasm-wasm32-graphite-webgpu"],
                         {"skia-build-wasm-wasm32-graphite-webgpu-release"})
        graphite = "skia-build-wasm-wasm32-graphite-webgpu-release"
        vector = "skia-build-wasm-wasm32-graphite-webgpu-simd-release"
        self.assertEqual(selections["161", "all"], selections["160", "all"] | {graphite, vector})
        self.assertEqual(selections["162", "all"], selections["161", "all"])
        for generic in ("wasm", "wasm-wasm32"):
            self.assertEqual(selections["161", generic], {scalar, simd, graphite})
        self.assertEqual(selections["161", "wasm-wasm32-graphite-webgpu-simd"], {vector})
        files = find_release_files_block(workflow).splitlines()
        self.assertIn("./skia-build-*/provenance-assets/*.json", files)
        self.assertIn("./skia-build-*-attestation/*.sigstore.json", files)
        for name in (scalar, simd, graphite, vector):
            self.assertEqual(files.count(f"./{name}/{name}.zip"), 1)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            subjects_by_cell = {}
            for name in (scalar, simd):
                cell = work / "cells" / name
                subjects_by_cell.update(stage_wasm_cell(cell, name))
            subprocess.run(
                ["bash", "-e", "-c", listing_script("attest-native")], check=True, cwd=work,
                env={**os.environ, "TEST_MODE": "false", "MILESTONE": "160", "PLATFORMS": "all",
                     "GITHUB_OUTPUT": str(work / "output"),
                     "GITHUB_STEP_SUMMARY": str(work / "summary")}, capture_output=True,
            )
            self.assertEqual(set((work / "cells.txt").read_text().split()), {scalar, simd})
            subjects = (work / "subjects.sha256").read_text().splitlines()
            self.assertEqual({name: digest for digest, name in map(str.split, subjects)}, subjects_by_cell)

    def test_full_matrix_refuses_a_missing_or_duplicate_graphite_simd_cell(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        selector = next(step["run"] for step in workflow["jobs"]["select-matrix"]["steps"]
                        if step.get("id") == "select")
        cells = json.loads((WORKFLOW.parents[2] / "tools/skia_matrix.json").read_text())
        vector, = [c for c in cells if c["variant"] == "graphite-webgpu-simd"]
        for count in (0, 1, 2):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "tools").mkdir()
                staged = [c for c in cells if c != vector] + [vector] * count
                (root / "tools/skia_matrix.json").write_text(json.dumps(staged))
                result = subprocess.run(
                    ["bash", "-e", "-c", selector], cwd=root, capture_output=True, text=True,
                    env={**os.environ, "MILESTONE": "161", "PLATFORMS": "all",
                         "GITHUB_OUTPUT": str(root / "out")})
                self.assertEqual(result.returncode == 0, count == 1, result.stderr)
                if count != 1:
                    self.assertIn("graphite-webgpu-simd", result.stderr)


def stage_wasm_cell(cell, name):
    records = cell / "provenance-assets"
    records.mkdir(parents=True)
    archive = cell / f"{name}.zip"
    archive.write_bytes(name.encode())
    subjects = {archive.name: sha256_file(archive)}
    for kind in ("legal-manifest", "emsdk-toolchain"):
        receipt = records / "receipt.json"
        receipt.write_text(json.dumps({"kind": kind, "archive": archive.name}))
        digest = sha256_file(receipt)
        asset = f"{name}.{kind}.sha256-{digest}.json"
        receipt.rename(records / asset)
        subjects[asset] = digest
    return subjects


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
    GRAPHITE = require_wasm_archives.GRAPHITE
    GRAPHITE_SIMD = "skia-build-wasm-wasm32-graphite-webgpu-simd-release"

    def stage(self, root, names, bundles):
        attestation = root / "att"
        attestation.mkdir(exist_ok=True)
        staged = {name: stage_wasm_cell(root / name, name) for name in names}
        for name in bundles:
            write_bundle(attestation, name, staged[name])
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

    def test_m161_requires_both_graphite_archives_and_bundles(self):
        names = self.NAMES + (self.GRAPHITE, self.GRAPHITE_SIMD)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attestation = self.stage(root, names, names)
            self.assertEqual(self.run_gate(161, root, attestation), [])
            for name in names:
                archive = root / name / f"{name}.zip"
                bundle, = attestation.glob(f"{name}.*")
                for path in [archive, bundle, *(root / name / "provenance-assets").iterdir()]:
                    with self.subTest(missing=path.name):
                        held = path.rename(root / "held")
                        errors = self.run_gate(161, root, attestation)
                        self.assertTrue(any(name in error for error in errors), errors)
                        self.assertEqual(bool(self.run_gate(161, root, None)), path == archive)
                        held.rename(path)

    def test_m161_refuses_scalar_bytes_in_the_graphite_simd_slot(self):
        names = self.NAMES + (self.GRAPHITE, self.GRAPHITE_SIMD)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attestation = self.stage(root, names, names)
            scalar = root / self.GRAPHITE / f"{self.GRAPHITE}.zip"
            vector = root / self.GRAPHITE_SIMD / f"{self.GRAPHITE_SIMD}.zip"
            vector.write_bytes(scalar.read_bytes())
            errors = self.run_gate(161, root, attestation)
            self.assertTrue(any(vector.name in error for error in errors), errors)

    def test_attestation_requires_the_four_wasm_archives_at_m161(self):
        names = self.NAMES + (self.GRAPHITE, self.GRAPHITE_SIMD)
        for missing in (None, *names):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                expected = {}
                for name in names:
                    if name != missing:
                        expected.update(stage_wasm_cell(root / "cells" / name, name))
                result = subprocess.run(
                    ["bash", "-e", "-c", listing_script("attest-native")], cwd=root,
                    text=True, capture_output=True,
                    env={**os.environ, "TEST_MODE": "false", "MILESTONE": "161", "PLATFORMS": "all",
                         "GITHUB_OUTPUT": str(root / "output"), "GITHUB_STEP_SUMMARY": str(root / "summary")})
                if missing:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"M161 requires {missing}.zip", result.stdout)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    subjects = (root / "subjects.sha256").read_text().splitlines()
                    self.assertEqual({n: d for d, n in map(str.split, subjects)}, expected)

    def test_a_bundle_for_other_bytes_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attestation = self.stage(root, self.NAMES, self.NAMES[:1])
            write_bundle(attestation, self.NAMES[1], {f"{self.NAMES[1]}.zip": "0" * 64})
            self.assertTrue(any("does not attest" in p for p in self.run_gate(160, root, attestation)))

    def test_release_refuses_each_missing_wasm_record(self):
        for name in self.NAMES:
            for kind in ("legal-manifest", "emsdk-toolchain"):
                with self.subTest(name=name, kind=kind), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    attestation = self.stage(root, self.NAMES, self.NAMES)
                    self.assertEqual(self.run_gate(160, root, attestation), [])
                    next((root / name / "provenance-assets").glob(f"*.{kind}.*")).unlink()
                    cli = [sys.executable, require_wasm_archives.__file__,
                           "--milestone", "160", "--archives", str(root)]
                    result = subprocess.run([*cli, "--attestation", str(attestation)],
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(f"{name}: expected one {kind} file, found 0 matches", result.stderr)
                    self.assertEqual(subprocess.run(cli, capture_output=True).returncode, 2)
                    self.assertEqual(self.run_gate(160, root, None), [])

    def test_release_refuses_records_outside_the_attestation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attestation = self.stage(root, self.NAMES, ())
            for name in self.NAMES:
                archive = root / name / f"{name}.zip"
                write_bundle(attestation, name, {archive.name: sha256_file(archive)})
            problems = self.run_gate(160, root, attestation)
            self.assertEqual(len(problems), 4, problems)
            self.assertTrue(all("does not attest" in problem for problem in problems))

    def test_release_refuses_duplicate_and_misnamed_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attestation = self.stage(root, self.NAMES, self.NAMES)
            records = root / self.NAMES[0] / "provenance-assets"
            legal = next(records.glob("*.legal-manifest.*"))
            legal.with_name(legal.name.replace(sha256_file(legal), "0" * 64)).write_bytes(legal.read_bytes())
            receipt = next(records.glob("*.emsdk-toolchain.*"))
            receipt.write_text("{}")
            problems = self.run_gate(161, root, attestation)
            self.assertTrue(any("found 2 matches" in problem for problem in problems), problems)
            self.assertTrue(any("does not carry its own sha256" in problem for problem in problems), problems)

    def test_older_milestones_accept_the_scalar_only_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attestation = self.stage(root, self.NAMES[:1], self.NAMES[:1])
            self.assertEqual(self.run_gate(158, root, attestation), [])
            self.assertEqual(self.run_gate(159, root, attestation), [])
            self.assertTrue(self.run_gate(160, root, attestation))

    def test_workflow_gates_attest_and_release_on_the_wasm_set(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        attest = workflow["jobs"]["attest-native"]
        self.assertIn("resolve-skia", attest["needs"])
        self.assertIn("M$MILESTONE requires", listing_script("attest-native"))
        self.assertIn("skia-build-wasm-wasm32-graphite-webgpu-release", listing_script("attest-native"))
        steps = workflow["jobs"]["create-release"]["steps"]
        gate = next(i for i, s in enumerate(steps) if "require_wasm_archives.py" in s.get("run", ""))
        publish = next(i for i, s in enumerate(steps) if "milestone_release.py publish" in s.get("run", ""))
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
        self.assertIn("matrix.variant != 'graphite-webgpu'", check["if"])
        self.assertLess(names.index("Package binaries"), steps.index(check))
        self.assertLess(steps.index(check), names.index("Upload artifact"))

        smoke = steps[names.index("Build Graphite WebGPU C++ smoke consumer")]
        self.assertIn("$source_root/third_party/externals/emsdk/upstream/emscripten/em++", smoke["run"])
        self.assertIn('port="$source_root/third_party/dawn/skia_emdawnwebgpu.py"', smoke["run"])
        self.assertIn('--use-port="$port"', smoke["run"])
        self.assertIn("ERROR_ON_UNDEFINED_SYMBOLS=1", smoke["run"])
        self.assertNotIn("ERROR_ON_UNDEFINED_SYMBOLS=0", smoke["run"])

    def test_attest_listing_refuses_a_missing_simd_archive_at_m160(self):
        for milestone, platforms, ok in (("160", "all", False), ("158", "all", True), ("160", "wasm", True)):
            with self.subTest(milestone=milestone, platforms=platforms), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                cell = work / "cells" / self.NAMES[0]
                stage_wasm_cell(cell, self.NAMES[0])
                result = subprocess.run(
                    ["bash", "-e", "-c", listing_script("attest-native")], cwd=work, capture_output=True,
                    env={**os.environ, "TEST_MODE": "false", "MILESTONE": milestone, "PLATFORMS": platforms,
                         "GITHUB_OUTPUT": str(work / "output"), "GITHUB_STEP_SUMMARY": str(work / "summary")},
                )
                self.assertEqual(result.returncode == 0, ok, result.stderr)


if __name__ == "__main__":
    unittest.main()
