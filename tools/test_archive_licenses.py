#!/usr/bin/env python3
"""License texts inside the Graphite WebGPU archive: packing, checking and wiring."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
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
        # Identical texts must still give one file per license.
        (self.src / "LICENSE").write_text("BSD\n")
        (zlib / "LICENSE").write_bytes("BSD\n".encode())
        (self.src / "include/core.h").write_text("int core(void);\n")
        (self.src / "core.c").write_text("core\n")
        (zlib / "inflate.c").write_text("inflate\n")
        self.commits = {}
        for name, repo in (("dawn", dawn), ("skia", self.src)):
            git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "commit", "--allow-empty", "-qm", name], check=True)
            self.commits[name] = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        self.out = self.tmp / "out"
        self.out.mkdir()
        (self.out / "build.ninja").write_text(
            "rule cc\n  command = cp $in $out && echo '$out: $in' > $out.d\n"
            "  depfile = $out.d\n  deps = gcc\n"
            "build obj/core.o: cc ../src/core.c\n"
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
            bundle.writestr(LIBRARY, library)
            bundle.writestr("build/wasm-graphite-webgpu/gn_args.txt", "summary\n")
        self.roots = {"source": self.src, "builder": self.builder}

    def manifest(self):
        graph = legal.BuildGraph(self.src, {"wasm32": self.out}, "ninja", builder_root=self.builder)
        cell = {"platform": "wasm", "variant": "graphite-webgpu", "configuration": "Release",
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

    def test_packed_archive_has_an_exhaustive_manifest_and_passes(self):
        manifest = self.packed()
        self.assertEqual(manifest["gaps"], [])
        self.assertEqual(legal.validate_manifest(manifest, self.archive), [])
        self.assertEqual(licenses.check(self.archive, manifest), [])
        self.assertEqual(licenses.check(self.archive), [])
        rows = {row["id"]: row for row in self.index()["licenses"]}
        self.assertEqual(sorted(rows), ["builder:LICENSE", "source:LICENSE",
                                        "source:third_party/externals/zlib/LICENSE"])
        self.assertEqual(rows["source:third_party/externals/zlib/LICENSE"]["covers"], [LIBRARY])
        self.assertEqual(rows["source:third_party/externals/zlib/LICENSE"]["component"],
                         "third_party/externals/zlib")
        with zipfile.ZipFile(self.archive) as bundle:
            self.assertEqual(bundle.read(ZLIB), b"BSD\n")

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
        self.assertProblem(manifest, "no license text for source:third_party/externals/zlib/LICENSE")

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
        self.assertLess(pack, names.index("Verify Graphite WebGPU slice"))
        self.assertLess(names.index("Write and prove Wasm legal manifest and toolchain receipt"), check)
        self.assertLess(check, names.index("Upload artifact"))
        self.assertIn("matrix.variant == 'graphite-webgpu'", steps[check]["if"])
        self.assertIn("archive_licenses.py check", steps[check]["run"])

    def test_release_checks_the_archive_before_publishing(self):
        jobs = yaml.safe_load((REPO / ".github/workflows/build-skia.yml").read_text())["jobs"]
        steps = jobs["create-release"]["steps"]
        names = [step.get("name") for step in steps]
        check = names.index("Require license texts in the Graphite WebGPU archive")
        self.assertIn("archive_licenses.py check", steps[check]["run"])
        self.assertLess(check, names.index("Guard published assets"))
        self.assertLess(check, names.index("Create release from verified artifacts"))


if __name__ == "__main__":
    unittest.main()
