import re
import unittest
from pathlib import Path

import yaml

from release_downloads import render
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
