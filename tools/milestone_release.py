#!/usr/bin/env python3
"""Guard Skia's full build and stage its complete asset set before publication."""

import argparse
import json
import os
import re
import time
from pathlib import Path

from release_asset_guard import Gh, existing_assets, plan, sha256_file, REFUSE, UPLOAD


def api(gh, endpoint, *args):
    return json.loads(gh._run("api", endpoint, *args).stdout)


def find_release(gh, tag):
    endpoint = f"repos/{gh.repo}/releases?per_page=100"
    matches = [r for page in api(gh, endpoint, "--paginate", "--slurp")
               for r in page if r["tag_name"] == tag]
    if len(matches) > 1:
        raise ValueError(f"More than one release uses {tag}")
    return matches[0] if matches else None


def get_release_by_id(gh, release_id, retries=3, backoff=0.1):
    endpoint = f"repos/{gh.repo}/releases/{release_id}"
    for attempt in range(retries):
        result = gh._run("api", endpoint, check=False)
        if result.returncode == 0:
            return json.loads(result.stdout)
        if not re.search(r"\bHTTP\s+404\b", result.stderr, re.IGNORECASE):
            raise ValueError(f"Could not read Skia draft {release_id}: "
                             f"{result.stderr.strip() or result.stdout.strip()}")
        if attempt + 1 < retries:
            time.sleep(backoff * (2 ** attempt))
    raise ValueError(f"Could not read Skia draft {release_id} by id after "
                     f"{retries} attempts: GitHub returned 404")


def verify_draft_identity(draft, release_id, tag, owner, builder_sha):
    if (draft.get("id") != release_id or draft.get("tag_name") != tag
            or not draft.get("draft")
            or owner not in (draft.get("body") or "").splitlines()
            or draft.get("target_commitish") != builder_sha):
        raise ValueError("The Skia draft changed before uploads")


def may_build(gh, tag, title, head, run_number=None, reason=""):
    if find_release(gh, tag) is not None:
        return f"{tag} already exists; resume a draft using the original workflow run."
    endpoint = f"repos/{gh.repo}/actions/workflows/build-skia.yml/runs?branch=main&per_page=100"
    for page in api(gh, endpoint, "--paginate", "--slurp"):
        for run in page["workflow_runs"]:
            if (run["display_title"] == title
                    and (run_number is None or run["run_number"] < run_number)
                    and run["conclusion"] != "cancelled"):
                if run["conclusion"] == "success":
                    jobs_endpoint = f"repos/{gh.repo}/actions/runs/{run['id']}/jobs?per_page=100"
                    jobs = [job for results in api(gh, jobs_endpoint, "--paginate", "--slurp")
                            for job in results["jobs"]]
                    if any(job["name"] == "resolve-skia" and job["conclusion"] == "skipped"
                           for job in jobs):
                        continue
                explicit_fix = (reason.strip() and head != run["head_sha"]
                                and run["conclusion"] in {"failure", "timed_out"})
                if not explicit_fix:
                    return f"{tag} already attempted in run {run['id']}; rerun failed jobs there."
    return "build"


def preflight(gh, tag, run_id, reason):
    current = api(gh, f"repos/{gh.repo}/actions/runs/{run_id}")
    return may_build(gh, tag, current["display_title"], current["head_sha"], current["run_number"], reason)


def verify_tag(gh, tag, builder_sha, allow_missing=False):
    result = gh._run("api", f"repos/{gh.repo}/git/ref/tags/{tag}", check=False)
    if result.returncode:
        if allow_missing and "HTTP 404" in result.stderr:
            return
        raise ValueError(f"Could not read the Skia tag {tag}: {result.stderr.strip()}")
    if json.loads(result.stdout)["object"]["sha"] != builder_sha:
        raise ValueError(f"{tag} points to a different builder commit")


def publish(gh, tag, notes, files, prerelease=False):
    local = {path.name: (path, sha256_file(path)) for path in files}
    if len(local) != len(files) or any(path.stat().st_size == 0 for path in files):
        raise ValueError("Duplicate or empty release assets")
    draft = find_release(gh, tag)
    builder_sha = os.environ["GITHUB_SHA"]
    owner = f"<!-- Built by Skia workflow run {os.environ['GITHUB_RUN_ID']} -->"
    draft_notes = notes.rstrip() + "\n\n" + owner
    if draft is None:
        draft = api(gh, f"repos/{gh.repo}/releases", "--method", "POST",
                    "-f", f"tag_name={tag}", "-f", f"body={draft_notes}",
                    "-f", f"target_commitish={builder_sha}", "-F", "draft=true")
    expected = {name: "sha256:" + digest for name, (_, digest) in local.items()}
    if not draft["draft"]:
        if {a["name"]: a.get("digest") for a in draft["assets"]} != expected:
            raise ValueError("Published Skia assets differ from this run")
        verify_tag(gh, tag, builder_sha)
        return
    if owner not in (draft.get("body") or "").splitlines() or draft["target_commitish"] != builder_sha:
        raise ValueError("Publication must use the Skia build that created the draft")
    release_id = draft["id"]
    for asset in draft["assets"]:
        if asset["name"] in local and asset.get("state") == "starter" and asset["size"] == 0:
            gh._run("api", "--method", "DELETE", f"repos/{gh.repo}/releases/assets/{asset['id']}")
    draft = get_release_by_id(gh, release_id)
    verify_draft_identity(draft, release_id, tag, owner, builder_sha)
    upload_url = draft.get("upload_url")
    if not upload_url:
        raise ValueError("The Skia draft has no asset upload URL")
    existing = existing_assets(gh, tag, draft)
    actions = plan(local, existing)
    if set(existing) - set(local) or any(action.kind == REFUSE for action in actions):
        raise ValueError("Draft assets differ; resume using the original workflow artifacts")
    for action in actions:
        if action.kind == UPLOAD:
            gh.upload_by_id(upload_url, action.path)
    draft = get_release_by_id(gh, release_id)
    verify_draft_identity(draft, release_id, tag, owner, builder_sha)
    if {a["name"]: a.get("digest") for a in draft["assets"]} != expected:
        raise ValueError("Skia draft assets have not verified")
    verify_tag(gh, tag, builder_sha, allow_missing=True)
    result = api(gh, f"repos/{gh.repo}/releases/{draft['id']}", "--method", "PATCH",
                 "-F", "draft=false", "-F", f"prerelease={str(prerelease).lower()}")
    if result["draft"] or result["tag_name"] != tag:
        raise ValueError("Could not verify Skia publication")
    verify_tag(gh, tag, builder_sha)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    methods = parser.add_subparsers(dest="method", required=True)
    check = methods.add_parser("preflight")
    check.add_argument("tag")
    check.add_argument("reason")
    watch = methods.add_parser("watch")
    watch.add_argument("tag")
    release = methods.add_parser("publish")
    release.add_argument("--prerelease", action="store_true")
    release.add_argument("tag")
    release.add_argument("notes", type=Path)
    release.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()
    gh = Gh(os.environ["GITHUB_REPOSITORY"])
    if args.method == "preflight":
        print(preflight(gh, args.tag, os.environ["GITHUB_RUN_ID"], args.reason))
    elif args.method == "watch":
        print(may_build(gh, args.tag, f"Build Skia {args.tag} release", os.environ["GITHUB_SHA"]))
    else:
        publish(gh, args.tag, args.notes.read_text(), args.files, args.prerelease)
