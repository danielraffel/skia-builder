import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import check_mac_unwind as check

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("builder", ROOT / "build-skia.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


class UnwindTests(unittest.TestCase):
    def test_native_target_flags_and_summaries(self):
        for target, arch in (("mac", "arm64"), ("ios", "arm64"), ("ios", "x86_64"),
                             ("visionos", "arm64"), ("linux", "x64"), ("linux", "arm64"),
                             ("win", "x64"), ("wasm", "wasm32")):
            build = builder.SkiaBuildScript()
            build.platform, build.variant = target, "gpu"
            with self.subTest(target=target, arch=arch), patch.dict(os.environ), \
                    patch.object(builder, "colored_print"), patch.object(builder.subprocess, "run") as run:
                run.return_value.stdout = "/sdk"
                build.generate_gn_args(arch)
                for args in (run.call_args.args[0][-1], build.generate_gn_args_summary(arch)):
                    self.assertEqual(args.count("-funwind-tables"), int(target not in ("wasm", "win")))
        for abi in ("arm64-v8a", "x86_64"):
            self.assertIn("-funwind-tables", builder.android_gn_args(abi, "/ndk"))

    def test_no_native_flags_in_wasm_args_or_smoke_link(self):
        for variant in ("gpu", "gpu-simd", "graphite-webgpu", "graphite-webgpu-simd"):
            build = builder.SkiaBuildScript()
            build.platform, build.variant = "wasm", variant
            with self.subTest(variant=variant), patch.object(builder, "colored_print"), \
                    patch.object(builder.subprocess, "run") as run:
                build.generate_gn_args("wasm32")
                for args in (run.call_args.args[0][-1], build.generate_gn_args_summary("wasm32")):
                    self.assertNotRegex(args, "unwind|visibility")
        workflow = (ROOT / ".github/workflows/build-skia.yml").read_text()
        smoke = workflow.split("- name: Build Graphite WebGPU C++ smoke consumer")[1].split("- name:")[0]
        self.assertNotRegex(smoke, "unwind|visibility")

    def test_dawn_target_only_once(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "BUILD.gn"
            anchor = '    "--build_dir=cmake_dawn",\n  ]'
            for data in ("", anchor * 2):
                path.write_text(data)
                with self.assertRaises(ValueError):
                    builder.enable_dawn_unwind(path)
            path.write_text(anchor)
            for _ in range(2):
                builder.enable_dawn_unwind(path)
            self.assertEqual(path.read_text().count('"--cxx_flags=-funwind-tables"'), 1)
            self.assertIn("if (is_mac || is_ios || is_linux)", path.read_text())

    def test_coalesced_ranges_and_missing_or_wrong_source(self):
        link = "[ 1] lib.a(member.o)\n0x1000 0x0 [0] __mh_execute_header\n" + "".join(
            f"0x{0x1010+i:x} 0x1 [1] {check.PREFIX}{name}\n" for i, name in enumerate(check.HELPERS))
        dump = ("function offset=0x15, 2nd level page offset=0x0000,\n"
                "function offset=0x10, encoding[1]=0x04000000\n"
                "function offset=0x14, encoding[0]=0x00000000")
        codes = check.encodings(link, dump, "lib.a")
        self.assertEqual(list(codes.values()), [0x04000000] * 4 + [0])
        with self.assertRaises(ValueError):
            check.encodings(link, dump, "other.a")
        with self.assertRaises(ValueError):
            check.encodings(link, dump.replace("0x15", "0x14"), "lib.a")
        with self.assertRaises(KeyError):
            check.encodings(link.splitlines()[0], dump, "lib.a")

    def test_gate_precedes_upload(self):
        workflow = (ROOT / ".github/workflows/build-skia.yml").read_text()
        gate = workflow.index("python3 tools/check_mac_unwind.py")
        self.assertIn("matrix.platform == 'mac'", workflow[:gate].split("- name:")[-1])
        self.assertLess(workflow.index("- name: Package binaries"), gate)
        self.assertLess(gate, workflow.index("actions/upload-artifact", workflow.index("- name: Package binaries")))


if __name__ == "__main__":
    unittest.main()
