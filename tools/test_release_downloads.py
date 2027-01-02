import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from release_downloads import ADDITIONAL_TARGETS, render
from matched_v8_link import updated_body, _provisional_line


ROOT = Path(__file__).resolve().parent.parent
REPO = "danielraffel/skia-builder"


class ReleaseDownloadsTest(unittest.TestCase):
    def test_all_workflow_zip_assets_have_one_download_row(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/build-skia.yml").read_text())
        step = next(
            step for step in workflow["jobs"]["create-release"]["steps"]
            if "RELEASE_FILES" in step.get("env", {})
        )
        archives = [
            Path(line) for line in step["env"]["RELEASE_FILES"].splitlines()
            if line.endswith(".zip")
        ]
        body = render("https://github.com", REPO, "chrome/m161-attested.3", "a" * 40, archives)
        self.assertCountEqual(
            re.findall(r"/releases/download/chrome/m161-attested\.3/([^\s)]+\.zip)", body),
            [archive.name for archive in archives],
        )
        self.assertIn("Simulator (arm64 and x86_64)", body)
        primary, additional = body.split("## Additional downloads")
        self.assertIn("Apple Vision Pro", primary)
        self.assertNotIn("Wasm SIMD", primary)
        self.assertIn("Requires WebGPU in the browser", additional)
        self.assertIn("static MSVC debug runtime (/MTd)", additional)
        self.assertIn("with device and simulator versions for iOS and visionOS", additional)
        self.assertIn("Download XCFramework", additional)

    def test_release_notes_require_the_selected_graphite_simd_download(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/build-skia.yml").read_text())
        step = next(s for s in workflow["jobs"]["create-release"]["steps"]
                    if "RELEASE_FILES" in s.get("env", {}))
        # Exercise only the local expansion and guide writer, before any remote action.
        prefix, marker, _ = step["run"].partition("> release-notes.md")
        self.assertTrue(marker)
        self.assertNotIn("milestone_release.py", prefix)
        patterns = step["env"]["RELEASE_FILES"]
        stem = "skia-build-wasm-wasm32-graphite-webgpu-simd-release"
        pattern = f"./{stem}/{stem}.zip"
        self.assertEqual(patterns.splitlines().count(pattern), 1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").symlink_to(ROOT, target_is_directory=True)
            for line in patterns.splitlines():
                if line.startswith("./skia-build-wasm-") and line.endswith(".zip"):
                    (root / line).parent.mkdir()
                    (root / line).touch()
            records = root / stem / "provenance-assets"
            records.mkdir()
            receipt = f"{stem}.emsdk-toolchain.sha256-{'a' * 64}.json"
            (records / receipt).touch()

            def guide(files, milestone="161"):
                return subprocess.run(
                    ["bash", "-c", prefix], cwd=root, capture_output=True, text=True,
                    env={**os.environ, "GITHUB_SERVER_URL": "https://github.com",
                         "GITHUB_REPOSITORY": REPO, "GITHUB_SHA": "a" * 40,
                         "SKIA_RELEASE": "chrome/m" + milestone, "RELEASE_TAG": "chrome/m" + milestone,
                         "RELEASE_FILES": files, "TEST_MODE": "false"})

            result = guide(patterns)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.count(f"/{stem}.zip)"), 1)
            self.assertIn(receipt, result.stdout)
            omitted = patterns.replace(pattern, "")
            result = guide(omitted)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(stem, result.stderr)
            (root / pattern).unlink()
            result = guide(patterns)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(stem, result.stderr)
            (root / pattern.replace("-simd-release", "-release")).unlink()
            earlier = guide(patterns, "160")
            self.assertEqual(earlier.returncode, 0, earlier.stderr)
            self.assertNotIn(stem, earlier.stdout)
            gpu_simd = "skia-build-wasm-wasm32-gpu-simd-release"
            (root / gpu_simd / f"{gpu_simd}.zip").unlink()
            legacy = guide(patterns, "159")
            self.assertEqual(legacy.returncode, 0, legacy.stderr)
            self.assertNotIn(gpu_simd, legacy.stdout)
            self.assertIn("/skia-build-wasm-wasm32-gpu-release.zip)", legacy.stdout)

    def test_missing_graphite_simd_download_row_fails_on_a_complete_m161_set(self):
        variants = ("gpu", "gpu-simd", "graphite-webgpu", "graphite-webgpu-simd")
        files = [Path(f"skia-build-wasm-wasm32-{variant}-release.zip") for variant in variants]
        target = "wasm-wasm32-graphite-webgpu-simd-release"
        with patch.dict(ADDITIONAL_TARGETS):
            ADDITIONAL_TARGETS.pop(target)
            with self.assertRaisesRegex(ValueError, "No download row for skia-build-" + target):
                render("https://github.com", REPO, "chrome/m161", "a" * 40, files, milestone=161)

    def test_records_are_listed_only_when_uploaded_for_that_archive(self):
        stem = "skia-build-mac-arm64-gpu-release"
        receipt = f"{stem}.apple-toolchain.sha256-{'a' * 64}.json"
        orphan = f"skia-build-linux-x64-gpu-release.legal-manifest.sha256-{'b' * 64}.json"
        files = list(map(Path, [f"{stem}.zip", receipt, orphan, "skia-release-lock.json"]))
        body = render("https://github.com", REPO, "chrome/m159", "a" * 40, files)
        self.assertIn(f"[Toolchain receipt](https://github.com/{REPO}/releases/download/chrome/m159/{receipt})", body)
        self.assertIn("skia-release-lock.json", body)
        self.assertNotIn(orphan, body)
        self.assertNotIn("License inventory", body)
        self.assertNotIn("## Additional downloads", body)

        original = body + "\n" + _provisional_line("159") + "\n"
        updated = updated_body(original, "159", "v8-m159")
        self.assertTrue(updated.startswith(body + "\n"))

    def test_the_xcframework_signature_is_listed_with_its_archive(self):
        signature = f"Skia.xcframework.provenance-attestation.sha256-{'c' * 64}.sigstore.json"
        base = f"https://github.com/{REPO}/releases/download/chrome/m161"
        row = f"| Apple XCFramework | [Build attestation]({base}/{signature}) |"
        for names, listed in ((["Skia.xcframework.zip", signature], True),
                              (["Skia.xcframework.zip"], False), ([signature], False)):
            with self.subTest(names=names):
                body = render("https://github.com", REPO, "chrome/m161", "a" * 40, list(map(Path, names)))
                self.assertEqual(row in body.split("## Build records")[1].splitlines(), listed)


if __name__ == "__main__":
    unittest.main()
