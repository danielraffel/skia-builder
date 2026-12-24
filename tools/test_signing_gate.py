#!/usr/bin/env python3
"""build-skia.yml may skip signing only in a run that cannot publish."""
from __future__ import annotations

import copy
import itertools
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

import require_signed_archives
from check_attestation_bundle import sha256_file
from test_m160_configuration import write_bundle
from test_publish_ref_gate import release_writer_reasons

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/build-skia.yml"
MAIN = "refs/heads/main"
SIGNERS = ("attest-apple", "attest-native")


def runs(job: dict, inputs: dict, ref: str) -> bool:
    """Evaluate a job's `if` for a run in which every earlier job did its work."""
    text = str(job.get("if", "true")).strip().removeprefix("${{").removesuffix("}}")
    text = re.sub(r"!cancelled\(\)|contains\(fromJSON\('[^']*'\), [\w.-]+\)|needs\.[\w.-]+ == '[^']*'", "True", text)
    text = re.sub(r"inputs\.(\w+)", lambda match: repr(inputs[match[1]]), text)
    text = text.replace("github.ref", repr(ref)).replace("&&", " and ").replace("||", " or ")
    text = re.sub(r"!(?!=)", " not ", text).replace("true", "True")
    return bool(eval(text.strip(), {"__builtins__": {}}))  # the repository's own workflow


def dispatches():
    for skip, test, platforms, tag, ref in itertools.product(
            (False, True), (False, True), ("all", "win", "win-x64", "win-arm64", "linux", "wasm"),
            ("", "chrome/m161"), (MAIN, "refs/heads/trial")):
        yield {"skip_release": skip, "test_mode": test, "platforms": platforms, "release_tag": tag}, ref


def publishers(jobs: dict) -> list[str]:
    # release-preflight has write access to see draft releases, before any build.
    return [name for name, job in jobs.items()
            if name != "release-preflight" and release_writer_reasons({}, job)]


def gate_problems(jobs: dict) -> list[str]:
    found = []
    for name in publishers(jobs):
        signers = SIGNERS if name == "create-release" else ("attest-native",)
        found += [f"{name} does not need {signer}" for signer in signers if signer not in jobs[name]["needs"]]
        if re.search(r"\b(always|cancelled|failure)\(\)", str(jobs[name].get("if", ""))):
            found.append(f"{name} can run after a job it needs was skipped")
    for inputs, ref in dispatches():
        publishing = [name for name in publishers(jobs) if runs(jobs[name], inputs, ref)]
        for signer in SIGNERS:
            signed = runs(jobs[signer], inputs, ref)
            if publishing and not signed:
                found.append(f"{publishing} would publish without {signer}: {inputs} {ref}")
            if not signed and not (inputs["skip_release"] and ref != MAIN):
                found.append(f"{signer} is skipped outside a branch trial: {inputs} {ref}")
        if publishing and not runs(jobs["require-signing"], inputs, ref):
            found.append(f"{publishing} would publish without require-signing: {inputs} {ref}")
    return found


class SigningGate(unittest.TestCase):
    def setUp(self):
        self.jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]

    def test_signing_is_skipped_only_when_nothing_can_be_published(self):
        self.assertEqual(len(publishers(self.jobs)), 4)
        self.assertEqual(gate_problems(self.jobs), [])

    def test_a_branch_trial_is_not_signed_and_a_main_rebuild_is(self):
        inputs = {"skip_release": True, "test_mode": False, "platforms": "win,wasm", "release_tag": "chrome/m161"}
        for signer in SIGNERS:
            self.assertFalse(runs(self.jobs[signer], inputs, "refs/heads/trial"))
            self.assertTrue(runs(self.jobs[signer], inputs, MAIN))

    def test_a_weakened_gate_is_caught(self):
        def edit(job, old, new):
            def apply(jobs):
                self.assertIn(old, jobs[job]["if"])
                jobs[job]["if"] = jobs[job]["if"].replace(old, new)
            return apply

        for label, change in {
            "signing skipped on every trial": edit("attest-native", " && github.ref != 'refs/heads/main'", ""),
            "signing skipped on every branch": edit("attest-apple", "inputs.skip_release && ", ""),
            "publishing with skip_release": edit("create-release", "!inputs.skip_release && ", ""),
            "publishing after a skipped job": edit("create-release", "!inputs", "!cancelled() && !inputs"),
            "no result check": edit("require-signing", "github.ref ==", "github.ref !="),
            "not waiting for signing": lambda jobs: jobs["create-release"]["needs"].remove("attest-apple"),
        }.items():
            with self.subTest(label):
                jobs = copy.deepcopy(self.jobs)
                change(jobs)
                self.assertNotEqual(gate_problems(jobs), [])

    def test_a_publishing_run_fails_unless_both_signing_jobs_succeeded(self):
        job = self.jobs["require-signing"]
        self.assertLessEqual(set(SIGNERS), set(job["needs"]))
        step = job["steps"][0]
        self.assertEqual(step["env"], {"APPLE": "${{ needs.attest-apple.result }}",
                                       "NATIVE": "${{ needs.attest-native.result }}"})
        for apple, native in itertools.product(("success", "skipped", "failure", ""), repeat=2):
            with self.subTest(apple=apple, native=native):
                ran = subprocess.run(["bash", "-e", "-c", step["run"]], capture_output=True,
                                     env={"APPLE": apple, "NATIVE": native})
                self.assertEqual(ran.returncode == 0, apple == native == "success")

    def test_the_release_checks_signatures_before_it_publishes(self):
        steps = self.jobs["create-release"]["steps"]
        check = next(i for i, s in enumerate(steps) if "require_signed_archives.py" in s.get("run", ""))
        self.assertEqual(steps[check]["if"], "${{ !inputs.test_mode }}")
        for command in ("release_asset_guard.py", "milestone_release.py publish"):
            self.assertLess(check, next(i for i, s in enumerate(steps) if command in s.get("run", "")))


class SignedArchives(unittest.TestCase):
    NAMES = {"skia-build-mac-arm64-gpu-release": "apple", "skia-build-win-x64-gpu-debug": "native"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name, signer in self.NAMES.items():
            records = self.root / name / "provenance-assets"
            records.mkdir(parents=True)
            files = [self.root / name / f"{name}.zip", records / f"{name}.legal-manifest.json"]
            for path in files:
                path.write_text(path.name)
            bundles = self.root / f"skia-build-{signer}-attestation"
            bundles.mkdir()
            write_bundle(bundles, name, {path.name: sha256_file(path) for path in files})

    def test_signed_archives_pass(self):
        self.assertEqual(require_signed_archives.problems(self.root), [])

    def test_an_unsigned_archive_is_refused(self):
        for signer in self.NAMES.values():
            next((self.root / f"skia-build-{signer}-attestation").iterdir()).unlink()
        found = require_signed_archives.problems(self.root)
        self.assertEqual(len(found), 2, found)
        self.assertIn("expected one attestation bundle, found 0", found[0])

    def test_a_file_changed_after_signing_is_refused(self):
        name = next(iter(self.NAMES))
        for path in (self.root / name / f"{name}.zip", self.root / name / f"provenance-assets/{name}.legal-manifest.json"):
            with self.subTest(path=path.name):
                before = path.read_text()
                path.write_text("changed")
                self.assertTrue(any(path.name in problem for problem in require_signed_archives.problems(self.root)))
                path.write_text(before)

    def test_no_archives_is_refused(self):
        with tempfile.TemporaryDirectory() as empty:
            self.assertNotEqual(require_signed_archives.problems(Path(empty)), [])


if __name__ == "__main__":
    unittest.main()
