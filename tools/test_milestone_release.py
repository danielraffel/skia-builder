#!/usr/bin/env python3
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import milestone_release as release


class MilestoneReleaseTests(unittest.TestCase):
    def test_same_inputs_and_active_builds_do_not_dispatch(self):
        gh = Mock(repo="owner/skia")
        old = dict(display_title="Build Skia chrome/m161 release", run_number=1,
                   conclusion="failure", head_sha="old", id=10, status="completed")
        with patch.object(release, "find_release", return_value=None), patch.object(
                release, "api", return_value=[{"workflow_runs": [old]}]):
            self.assertIn("already attempted", release.may_build(gh, "chrome/m161", old["display_title"], "old"))
            self.assertIn("already attempted", release.may_build(gh, "chrome/m161", old["display_title"], "new"))
            self.assertEqual(release.may_build(
                gh, "chrome/m161", old["display_title"], "new", reason="Fix Wasm"), "build")
            old["status"] = "in_progress"
            old["conclusion"] = None
            self.assertIn("already attempted", release.may_build(
                gh, "chrome/m161", old["display_title"], "new", reason="Fix Wasm"))

    def test_published_m161_never_rebuilds_under_same_tag(self):
        with patch.object(release, "find_release", return_value={"draft": False}):
            self.assertIn("already exists", release.may_build(
                Mock(), "chrome/m161", "Build Skia chrome/m161 release", "new"))

    def test_conflicting_tag_is_rejected_before_promotion(self):
        gh = Mock(repo="owner/skia")
        gh._run.return_value = Mock(returncode=0, stdout='{"object":{"sha":"different"}}')
        with self.assertRaisesRegex(ValueError, "different builder commit"):
            release.verify_tag(gh, "chrome/m161", "expected", allow_missing=True)

    def test_resume_skia_draft_upload(self):
        with TemporaryDirectory() as tmp:
            existing = Path(tmp) / "existing.zip"
            missing = Path(tmp) / "missing.zip"
            existing.write_bytes(b"first")
            missing.write_bytes(b"second")

            def asset(path):
                return dict(id=1, name=path.name, digest="sha256:" + release.sha256_file(path))

            draft = dict(id=1, draft=True, tag_name="chrome/m161", assets=[asset(existing)],
                         target_commitish="f" * 40, body="Notes\n\n<!-- Built by Skia workflow run 7 -->")
            complete = dict(draft, assets=[asset(existing), asset(missing)])
            gh = Mock(repo="owner/skia")
            gh.asset_digest.return_value = release.sha256_file(existing)
            with (patch.object(release, "find_release", side_effect=[draft, draft, complete]),
                  patch.object(release, "api", return_value=dict(complete, draft=False)) as api,
                  patch.object(release, "verify_tag") as verify_tag,
                  patch.dict(os.environ, GITHUB_RUN_ID="7", GITHUB_SHA="f" * 40)):
                release.publish(gh, "chrome/m161", "Notes", [existing, missing])
            gh.upload.assert_called_once_with("chrome/m161", missing)
            api.assert_called_once()
            self.assertEqual(verify_tag.call_count, 2)


if __name__ == "__main__":
    unittest.main()
