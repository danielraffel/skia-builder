#!/usr/bin/env python3
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import milestone_release as release


class FakeGh:
    def __init__(self, responses):
        self.repo = "owner/skia"
        self.responses = iter(responses)
        self.calls = []
        self.uploaded = []
        self.release_uploads = []

    def _run(self, *args, check=True):
        self.calls.append(args)
        return next(self.responses)

    def upload(self, tag, path):
        self.uploaded.append((tag, path))

    def upload_by_id(self, release_id, path):
        self.release_uploads.append((release_id, path))


def completed(payload, returncode=0, stderr=""):
    return Mock(returncode=returncode, stdout=json.dumps(payload), stderr=stderr)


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

    def test_publish_uses_by_id_when_list_misses_new_draft(self):
        with TemporaryDirectory() as tmp:
            asset_path = Path(tmp) / "release.zip"
            asset_path.write_bytes(b"release")
            digest = release.sha256_file(asset_path)
            draft = dict(id=42, draft=True, tag_name="chrome/m161", assets=[],
                         target_commitish="f" * 40,
                         upload_url="https://uploads.github.com/repos/owner/skia/releases/42/assets{?name,label}",
                         body="Notes\n\n<!-- Built by Skia workflow run 7 -->")
            complete = dict(draft, assets=[dict(id=9, name=asset_path.name,
                                                digest="sha256:" + digest)])
            gh = FakeGh([
                completed([[]]),
                completed(draft),
                completed(draft),
                completed(complete),
                completed({"draft": False, "tag_name": "chrome/m161"}),
            ])
            with patch.object(release, "verify_tag"), patch.dict(
                    os.environ, GITHUB_RUN_ID="7", GITHUB_SHA="f" * 40):
                release.publish(gh, "chrome/m161", "Notes", [asset_path])
            self.assertEqual(gh.release_uploads, [(draft["upload_url"], asset_path)])
            by_id_calls = [
                call for call in gh.calls
                if call[1] == "repos/owner/skia/releases/42" and "--method" not in call
            ]
            self.assertEqual(len(by_id_calls), 2)

    def test_publish_retries_transient_by_id_404(self):
        with TemporaryDirectory() as tmp:
            asset_path = Path(tmp) / "release.zip"
            asset_path.write_bytes(b"release")
            digest = release.sha256_file(asset_path)
            draft = dict(id=42, draft=True, tag_name="chrome/m161", assets=[],
                         target_commitish="f" * 40,
                         upload_url="https://uploads.github.com/repos/owner/skia/releases/42/assets{?name,label}",
                         body="Notes\n\n<!-- Built by Skia workflow run 7 -->")
            complete = dict(draft, assets=[dict(id=9, name=asset_path.name,
                                                digest="sha256:" + digest)])
            gh = FakeGh([
                completed([[]]), completed(draft),
                completed({}, returncode=1, stderr="HTTP 404: Not Found"),
                completed(draft), completed(complete),
                completed({"draft": False, "tag_name": "chrome/m161"}),
            ])
            with patch.object(release.time, "sleep") as sleep, patch.object(
                    release, "verify_tag"), patch.dict(
                    os.environ, GITHUB_RUN_ID="7", GITHUB_SHA="f" * 40):
                release.publish(gh, "chrome/m161", "Notes", [asset_path])
            self.assertEqual(gh.release_uploads, [(draft["upload_url"], asset_path)])
            self.assertEqual(sleep.call_count, 1)

    def test_publish_rejects_changed_draft_identity_before_upload(self):
        with TemporaryDirectory() as tmp:
            asset_path = Path(tmp) / "release.zip"
            asset_path.write_bytes(b"release")
            draft = dict(id=42, draft=True, tag_name="chrome/m161", assets=[],
                         target_commitish="f" * 40,
                         upload_url="https://uploads.github.com/repos/owner/skia/releases/42/assets{?name,label}",
                         body="Notes\n\n<!-- Built by Skia workflow run 7 -->")
            retagged = dict(draft, tag_name="chrome/m162")
            gh = FakeGh([completed([[]]), completed(draft), completed(retagged)])
            with patch.dict(os.environ, GITHUB_RUN_ID="7", GITHUB_SHA="f" * 40):
                with self.assertRaisesRegex(ValueError, "draft changed"):
                    release.publish(gh, "chrome/m161", "Notes", [asset_path])
            self.assertEqual(gh.release_uploads, [])

    def test_get_release_by_id_does_not_retry_non_404_text(self):
        gh = FakeGh([completed({}, returncode=1, stderr="request failed: 404 bytes")])
        with patch.object(release.time, "sleep") as sleep:
            with self.assertRaisesRegex(ValueError, "request failed: 404 bytes"):
                release.get_release_by_id(gh, 42)
        sleep.assert_not_called()

    def test_publish_fails_closed_when_by_id_read_stays_404(self):
        with TemporaryDirectory() as tmp:
            asset_path = Path(tmp) / "release.zip"
            asset_path.write_bytes(b"release")
            draft = dict(id=42, draft=True, tag_name="chrome/m161", assets=[],
                         target_commitish="f" * 40,
                         body="Notes\n\n<!-- Built by Skia workflow run 7 -->")
            gh = FakeGh([
                completed([[]]),
                completed(draft),
                completed({}, returncode=1, stderr="HTTP 404 Not Found"),
                completed({}, returncode=1, stderr="HTTP 404 Not Found"),
                completed({}, returncode=1, stderr="HTTP 404 Not Found"),
            ])
            with patch.object(release.time, "sleep"), patch.dict(
                    os.environ, GITHUB_RUN_ID="7", GITHUB_SHA="f" * 40):
                message = "Could not read Skia draft 42 by id after 3 attempts"
                with self.assertRaisesRegex(ValueError, message):
                    release.publish(gh, "chrome/m161", "Notes", [asset_path])

    def test_resume_skia_draft_upload(self):
        with TemporaryDirectory() as tmp:
            existing = Path(tmp) / "existing.zip"
            missing = Path(tmp) / "missing.zip"
            existing.write_bytes(b"first")
            missing.write_bytes(b"second")

            def asset(path):
                return dict(id=1, name=path.name, digest="sha256:" + release.sha256_file(path))

            draft = dict(id=1, draft=True, tag_name="chrome/m161", assets=[asset(existing)],
                         target_commitish="f" * 40,
                         upload_url="https://uploads.github.com/repos/owner/skia/releases/1/assets{?name,label}",
                         body="Notes\n\n<!-- Built by Skia workflow run 7 -->")
            complete = dict(draft, assets=[asset(existing), asset(missing)])
            gh = Mock(repo="owner/skia")
            gh.asset_digest.return_value = release.sha256_file(existing)
            with (patch.object(release, "find_release", return_value=draft),
                  patch.object(release, "get_release_by_id", side_effect=[draft, complete]),
                  patch.object(release, "api", return_value=dict(complete, draft=False)) as api,
                  patch.object(release, "verify_tag") as verify_tag,
                  patch.dict(os.environ, GITHUB_RUN_ID="7", GITHUB_SHA="f" * 40)):
                release.publish(gh, "chrome/m161", "Notes", [existing, missing])
            gh.upload_by_id.assert_called_once_with(draft["upload_url"], missing)
            api.assert_called_once()
            self.assertEqual(verify_tag.call_count, 2)


if __name__ == "__main__":
    unittest.main()
