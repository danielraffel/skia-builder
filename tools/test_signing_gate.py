#!/usr/bin/env python3
"""build-skia.yml builds what a run asks for, and signs it if it can be published."""
from __future__ import annotations

import copy
import itertools
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

import require_signed_archives
from check_attestation_bundle import sha256_file
from test_m160_configuration import write_bundle
from test_publish_ref_gate import MAIN_GATE, release_writer_reasons

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
WORKFLOW = WORKFLOWS / "build-skia.yml"
MAIN = "refs/heads/main"
SIGNERS = ("attest-apple", "attest-native")
TRIAL = {"skip_release": True, "test_mode": False, "platforms": "win,win-arm64,wasm",
         "release_tag": "chrome/m161-attested.4"}


STATUS_FUNCTION = re.compile(r"\b(?:success|always|cancelled|failure)\(\)")


def needed(job: dict) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else needs


def run_results(jobs: dict, inputs: dict, ref: str, failing: str = "") -> dict[str, str]:
    """Each job's result by GitHub's rules, when at most ``failing`` fails, after writing its outputs.

    A condition without a status function also requires that no job above it,
    direct or not, was skipped or failed.
    """
    results: dict[str, str] = {}
    untouched: dict[str, bool] = {}

    def visit(name: str) -> None:
        if name in results:
            return
        job = jobs[name]
        for need in needed(job):
            visit(need)
        untouched[name] = all(results[need] == "success" and untouched[need] for need in needed(job))
        text = str(job.get("if", "true")).strip().removeprefix("${{").removesuffix("}}")
        allowed = bool(STATUS_FUNCTION.search(text)) or untouched[name]
        text = text.replace("!cancelled()", "True")
        text = re.sub(r"needs\.([\w-]+)\.result", lambda m: repr(results[m[1]]), text)
        text = re.sub(r"needs\.([\w-]+)\.outputs\.proceed",
                      lambda m: repr("" if results[m[1]] == "skipped" else "true"), text)
        text = re.sub(r"contains\(fromJSON\('([^']*)'\), ('[^']*')\)", r"(\2 in \1)", text)
        text = re.sub(r"contains\(inputs\.(\w+), ('[^']*')\)", lambda m: f"({m[2]} in {inputs[m[1]]!r})", text)
        text = re.sub(r"inputs\.(\w+)", lambda m: repr(inputs[m[1]]), text)
        text = text.replace("github.ref", repr(ref)).replace("&&", " and ").replace("||", " or ")
        text = re.sub(r"!(?!=)", " not ", text)
        text = re.sub(r"(?<!')\btrue\b(?!')", "True", text)
        ran = allowed and eval(text.strip(), {"__builtins__": {}})  # the repository's own workflow
        results[name] = "skipped" if not ran else "failure" if name == failing else "success"

    for name in jobs:
        visit(name)
    return results


def dispatches():
    for skip, test, platforms, tag, ref in itertools.product(
            (False, True), (False, True), ("all", "win", "win-x64", "win-arm64", "linux", "wasm"),
            ("", "chrome/m161"), (MAIN, "refs/heads/trial", "refs/tags/chrome/m161")):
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
        if "!inputs.skip_release &&" not in str(jobs[name].get("if", "")):
            found.append(f"{name} does not refuse skip_release itself")
    for inputs, ref in dispatches():
        results = run_results(jobs, inputs, ref)
        if results["build-skia"] != "success":
            found.append(f"nothing is built: {inputs} {ref}")
        publishing = [name for name in publishers(jobs) if results[name] == "success"]
        for signer in SIGNERS:
            signed = results[signer] == "success"
            if publishing and not signed:
                found.append(f"{publishing} would publish without {signer}: {inputs} {ref}")
            if signed and ref != MAIN:
                found.append(f"{signer} signs off main: {inputs} {ref}")
            if not signed and ref == MAIN:
                found.append(f"{signer} is skipped on main: {inputs} {ref}")
        if publishing and results["require-signing"] != "success":
            found.append(f"{publishing} would publish without require-signing: {inputs} {ref}")
    return found


def can_sign(workflow: dict, job: dict) -> bool:
    permissions = job["permissions"] if "permissions" in job else workflow.get("permissions")
    if isinstance(permissions, str):
        return permissions == "write-all"
    return any((permissions or {}).get(name) == "write" for name in ("id-token", "attestations"))


def failure_problems(jobs: dict) -> list[str]:
    """Jobs that still run after a job above them failed.

    ``require-signing`` may: it only fails the run. It is not needed when nothing was resolved.
    """
    def above(name: str) -> set[str]:
        return set(needed(jobs[name])).union(*(above(need) for need in needed(jobs[name])))

    found = []
    release = {**TRIAL, "platforms": "all", "skip_release": False}
    for inputs, ref in ((release, MAIN), (TRIAL, MAIN), (TRIAL, "refs/heads/trial"),
                        ({**TRIAL, "platforms": "linux"}, MAIN)):
        for failing in jobs:
            results = run_results(jobs, inputs, ref, failing)
            if results[failing] != "failure":
                continue
            found += [f"{name} runs after {failing} failed: {inputs} {ref}" for name in jobs
                      if failing in above(name) and results[name] != "skipped"
                      and not (name == "require-signing" and failing != "resolve-skia")]
    return found


class SigningGate(unittest.TestCase):
    def setUp(self):
        self.jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]

    def test_every_run_on_main_signs_and_no_other_run_does(self):
        self.assertEqual(len(publishers(self.jobs)), 4)
        self.assertEqual(gate_problems(self.jobs), [])

    def test_every_job_that_can_sign_runs_only_on_main(self):
        signers = []
        for path in sorted(WORKFLOWS.glob("*.yml")):
            workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
            for name, job in workflow["jobs"].items():
                if can_sign(workflow, job):
                    signers.append((path.name, name))
                    with self.subTest(workflow=path.name, job=name):
                        condition = str(job.get("if", "")).strip().removeprefix("${{").removesuffix("}}")
                        self.assertNotIn("||", condition)
                        self.assertIn(MAIN_GATE, [part.strip() for part in condition.split("&&")])
        self.assertEqual(signers, [("build-skia.yml", "attest-apple"), ("build-skia.yml", "attest-native"),
                                   ("rebind-provenance.yml", "attest")])
        self.assertTrue(can_sign({"permissions": "write-all"}, {}))
        self.assertTrue(can_sign({"permissions": {"id-token": "write"}}, {}))
        self.assertFalse(can_sign({"permissions": {"id-token": "write"}}, {"permissions": {}}))

    def test_a_branch_trial_builds_unsigned_and_a_main_rebuild_is_signed(self):
        for ref, signed in (("refs/heads/trial", "skipped"), (MAIN, "success")):
            results = run_results(self.jobs, TRIAL, ref)
            self.assertEqual(results["build-skia"], "success")
            self.assertEqual({results[signer] for signer in SIGNERS}, {signed})
            self.assertEqual({results[name] for name in publishers(self.jobs)}, {"skipped"})

    def test_native_signing_accepts_a_skipped_portable_build_but_not_a_failed_one(self):
        # attest-native reads this result through contains(fromJSON(...), ...).
        for platforms, failing, portable, signed in (
                ("linux", "", "success", "success"),
                ("win-x64", "", "skipped", "success"),
                ("linux", "portable-linux-x64", "failure", "skipped")):
            with self.subTest(platforms=platforms, failing=failing):
                results = run_results(self.jobs, {**TRIAL, "platforms": platforms}, MAIN, failing)
                self.assertEqual((results["portable-linux-x64"], results["attest-native"]), (portable, signed))

    def test_apple_signing_waits_for_the_xcframework_when_there_is_one(self):
        release = {**TRIAL, "platforms": "all", "skip_release": False}
        for inputs, failing, framework, signed in (
                (release, "", "success", "success"),
                (TRIAL, "", "skipped", "success"),
                (release, "create-xcframework", "failure", "skipped")):
            with self.subTest(framework=framework):
                results = run_results(self.jobs, inputs, MAIN, failing)
                self.assertEqual((results["create-xcframework"], results["attest-apple"]), (framework, signed))
        steps = self.jobs["attest-apple"]["steps"]
        download = next(i for i, s in enumerate(steps) if s.get("with", {}).get("name") == "Skia.xcframework")
        self.assertEqual(steps[download]["if"], "needs.create-xcframework.result == 'success'")
        self.assertEqual(steps[download]["with"]["path"], "xcframework")
        self.assertLess(download, next(i for i, s in enumerate(steps) if s.get("id") == "subjects"))

    def test_a_full_release_runs_every_job_but_the_backfills(self):
        results = run_results(self.jobs, {**TRIAL, "platforms": "all", "skip_release": False}, MAIN)
        self.assertEqual({name for name, result in results.items() if result == "skipped"},
                         {name for name in self.jobs if name.endswith("-backfill")})

    def test_a_skipped_job_skips_those_below_it(self):
        # Run 51653914831: these conditions built nothing, and the run passed.
        self.jobs["select-matrix"]["if"] = "needs.resolve-skia.outputs.proceed == 'true'"
        del self.jobs["build-skia"]["if"]
        results = run_results(self.jobs, TRIAL, "refs/heads/trial")
        self.assertEqual([name for name, result in results.items() if result == "success"], ["resolve-skia"])
        self.assertNotEqual(gate_problems(self.jobs), [])

    def test_nothing_runs_after_a_failed_job(self):
        self.assertEqual(failure_problems(self.jobs), [])
        # Each check is needed: a job can write proceed=true and then fail.
        for need, names in {
            "resolve-skia": ("select-matrix", "portable-linux-x64", "require-signing"),
            "release-preflight": ("resolve-skia",),
        }.items():
            for name in names:
                with self.subTest(name):
                    jobs = copy.deepcopy(self.jobs)
                    check = f"needs.{need}.result == 'success' && "
                    self.assertIn(check, jobs[name]["if"])
                    jobs[name]["if"] = jobs[name]["if"].replace(check, "")
                    self.assertIn(f"{name} runs after {need} failed", " ".join(failure_problems(jobs)))

    def test_every_job_that_overrides_the_skip_checks_the_resolver(self):
        for name, job in self.jobs.items():
            if name != "resolve-skia" and STATUS_FUNCTION.search(str(job.get("if", ""))):
                with self.subTest(name):
                    self.assertIn("resolve-skia", needed(job))
                    self.assertIn("&& needs.resolve-skia.result == 'success' &&", job["if"])

    def test_a_weakened_gate_is_caught(self):
        def edit(job, old, new):
            def apply(jobs):
                self.assertIn(old, jobs[job]["if"])
                jobs[job]["if"] = jobs[job]["if"].replace(old, new)
            return apply

        for label, change in {
            "native signing off main": edit("attest-native", " && github.ref == 'refs/heads/main'", ""),
            "Apple signing off main": edit("attest-apple", " && github.ref == 'refs/heads/main'", ""),
            "no signing on main with skip_release": edit("attest-apple", "github.ref ==", "!inputs.skip_release && github.ref =="),
            "publishing with skip_release": edit("create-release", "!inputs.skip_release && ", ""),
            "publishing after a skipped job": edit("create-release", "!inputs", "!cancelled() && !inputs"),
            "no result check": edit("require-signing", "github.ref ==", "github.ref !="),
            "not waiting for signing": lambda jobs: jobs["create-release"]["needs"].remove("attest-apple"),
        }.items():
            with self.subTest(label):
                jobs = copy.deepcopy(self.jobs)
                change(jobs)
                self.assertNotEqual(gate_problems(jobs), [])

    def test_a_run_that_would_sign_and_publish_nothing_is_refused_before_the_build(self):
        step = next(step for step in self.jobs["resolve-skia"]["steps"] if step.get("id") == "lock")
        self.assertEqual(step["env"]["PLATFORMS"], "${{ inputs.platforms }}")
        with tempfile.TemporaryDirectory() as td:
            # The first command after the checks: reaching it means the run was accepted.
            stub = Path(td) / "python3"
            stub.write_text("#!/bin/sh\nexit 99\n")
            stub.chmod(0o755)

            def accepted(inputs, ref):
                run = subprocess.run(["bash", "-c", step["run"]], cwd=td, capture_output=True, text=True, env={
                    "PATH": f"{td}{os.pathsep}{os.environ['PATH']}", "GITHUB_REF": ref,
                    "SKIP_RELEASE": str(inputs["skip_release"]).lower(),
                    "TEST_MODE": str(inputs["test_mode"]).lower(), "PLATFORMS": inputs["platforms"],
                    "RELEASE_TAG": inputs["release_tag"], "SKIA_BRANCH": "chrome/m161"})
                self.assertIn(run.returncode, (1, 99), run.stderr)
                self.assertEqual(run.returncode == 1, "::error::" in run.stdout)
                return run.returncode == 99

            empty = [({**inputs, "platforms": blank}, ref) for inputs, ref in dispatches()
                     if inputs["platforms"] == "all" for blank in ("", " ")]
            refused = 0
            for inputs, ref in [*dispatches(), *empty]:
                results = run_results(self.jobs, inputs, ref)
                publishes = any(results[name] == "success" for name in publishers(self.jobs))
                if not inputs["platforms"].strip():
                    expected = False
                elif inputs["skip_release"]:
                    expected = True
                elif ref == MAIN:
                    expected = publishes or inputs["test_mode"]
                else:
                    expected = inputs["platforms"] != "all" and not inputs["release_tag"]
                refused += ref == MAIN and bool(inputs["platforms"].strip()) and not expected
                with self.subTest(inputs=inputs, ref=ref):
                    self.assertEqual(accepted(inputs, ref), expected)
            self.assertEqual(refused, 10)

    def test_successor_requires_the_approved_commit_and_base_lock(self):
        step = next(s for s in self.jobs["resolve-skia"]["steps"] if s.get("id") == "lock")
        head = "a" * 40
        lock = {"milestone": 161, "skia_release_tag": "chrome/m161", "built_skia": "1" * 40, "built_dawn": "2" * 40}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "base.json"
            source.write_text(json.dumps(lock))
            digest = sha256_file(source)
            stub = root / "gh"
            stub.write_text("#!/bin/sh\ncp ../base.json published-lock/skia-release-lock.json\n")
            stub.chmod(0o755)
            for sha, expected, trial, ok in (
                (head, digest, False, True), ("b" * 40, digest, False, False),
                ("", digest, False, False), (head, "", False, False),
                (head, "e" * 64, False, False), ("", "", True, True),
            ):
                with self.subTest(sha=sha, expected=expected, trial=trial), tempfile.TemporaryDirectory(dir=root) as td:
                    work = Path(td)
                    (work / "tools").symlink_to(WORKFLOW.parents[2] / "tools", target_is_directory=True)
                    out = work / "output"
                    result = subprocess.run(["bash", "-c", step["run"]], cwd=work, capture_output=True, text=True,
                                            env={"PATH": f"{root}{os.pathsep}{os.environ['PATH']}",
                                                 "GITHUB_OUTPUT": str(out), "GITHUB_REPOSITORY": "example/builder",
                                                 "GITHUB_REF": MAIN, "GITHUB_SHA": head, "PLATFORMS": "all",
                                                 "TEST_MODE": "false", "SKIP_RELEASE": str(trial).lower(),
                                                 "SKIA_BRANCH": "chrome/m161", "RELEASE_TAG": TRIAL["release_tag"],
                                                 "RELEASE_REASON": "Correct libraries", "EXPECTED_BUILDER_SHA": sha,
                                                 "EXPECTED_LOCK_SHA256": expected})
                    self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
                    if ok:
                        self.assertIn("proceed=true", out.read_text())
                        self.assertIn("skia=" + lock["built_skia"], out.read_text())
                    else:
                        self.assertIn("::error::", result.stdout)
                        self.assertFalse((work / "skia-release-lock.json").exists())
                        self.assertNotIn("proceed=true", out.read_text() if out.exists() else "")
        self.assertEqual(step["env"]["EXPECTED_BUILDER_SHA"], "${{ inputs.expected_builder_sha }}")
        self.assertEqual(step["env"]["EXPECTED_LOCK_SHA256"], "${{ inputs.expected_lock_sha256 }}")

    def test_the_separate_xcframework_workflow_cannot_change_a_release(self):
        # It does not sign, so what it makes must not reach a release.
        workflow = yaml.safe_load((WORKFLOWS / "create-xcframework.yml").read_text(encoding="utf-8"))
        for name, job in workflow["jobs"].items():
            self.assertEqual(job["permissions"], {"contents": "read"})
            self.assertEqual(release_writer_reasons(workflow, job), [], name)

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
        self.framework = self.root / "Skia.xcframework/Skia.xcframework.zip"
        self.framework.parent.mkdir()
        self.framework.write_text("framework")
        self.framework_bundle = write_bundle(self.root / "skia-build-apple-attestation", "Skia.xcframework",
                                             {self.framework.name: sha256_file(self.framework)})

    def test_the_xcframework_needs_its_own_signature(self):
        self.framework.write_text("changed")
        self.assertIn("does not attest Skia.xcframework.zip", " ".join(require_signed_archives.problems(self.root)))
        self.framework_bundle.unlink()
        self.assertEqual(require_signed_archives.problems(self.root),
                         ["Skia.xcframework.zip: expected one attestation bundle, found 0"])
        self.framework.unlink()
        self.assertEqual(require_signed_archives.problems(self.root),
                         ["Skia.xcframework/Skia.xcframework.zip is missing"])

    def test_every_archive_the_release_publishes_is_checked(self):
        steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["create-release"]["steps"]
        files = next(s["env"]["RELEASE_FILES"] for s in steps if "RELEASE_FILES" in s.get("env", {})).split()
        archives = [path for path in files if path.endswith(".zip")]
        self.assertGreater(len(archives), 10)
        with tempfile.TemporaryDirectory() as unsigned:
            for path in archives:
                (Path(unsigned) / path).parent.mkdir(parents=True)
                (Path(unsigned) / path).touch()
            found = require_signed_archives.problems(Path(unsigned))
        self.assertEqual(sorted(found), sorted(
            f"{Path(path).name}: expected one attestation bundle, found 0" for path in archives))

    def test_signed_archives_pass(self):
        self.assertEqual(require_signed_archives.problems(self.root), [])

    def test_an_unsigned_archive_is_refused(self):
        for name, signer in self.NAMES.items():
            next((self.root / f"skia-build-{signer}-attestation").glob(f"{name}.*")).unlink()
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
