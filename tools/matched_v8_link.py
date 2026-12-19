#!/usr/bin/env python3
"""Reconcile Skia milestone release notes to an exact matched V8 release."""

import argparse
import hashlib
import json
import os
import re
import subprocess


V8_REPO = "danielraffel/v8-builder"
SKIA_TAG = re.compile(r"^chrome/m(?P<milestone>[0-9]+)(?:-attested\.(?P<successor>[1-9][0-9]*))?$")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
V8_TAG = re.compile(
    r"^v8-m(?P<milestone>[0-9]+)-"
    r"(?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]+)?)-"
    r"(?P<revision>[0-9a-f]{12})$"
)
PLATFORMS = (
    "android-arm64",
    "ios-simulator-arm64",
    "linux-arm64",
    "linux-x64",
    "mac-arm64",
    "mac-x86_64",
    "win-arm64",
    "win-x64",
)
PLATFORM_ARCHES = {
    ("android", "arm64"),
    ("ios", "arm64"),
    ("linux", "arm64"),
    ("linux", "x64"),
    ("mac", "arm64"),
    ("mac", "x86_64"),
    ("win", "arm64"),
    ("win", "x64"),
}
SHA40 = re.compile(r"^[0-9a-f]{40}$")


def _published(release):
    return (
        not release.get("draft", False)
        and not release.get("prerelease", False)
        and bool(release.get("published_at"))
    )


def _asset(release, name):
    return next(
        (asset for asset in release.get("assets", []) if asset.get("name") == name),
        None,
    )


def _complete_v8_assets(release, tag):
    suffix = tag.removeprefix("v8-")
    required = {"release-metadata.json"}
    required.update(f"v8-{platform}-{suffix}.zip" for platform in PLATFORMS)
    assets = {asset.get("name") for asset in release.get("assets", [])}
    return required <= assets


def _canonical_v8_candidates(releases, milestone):
    candidates = []
    for release in releases:
        tag = release.get("tag_name", "")
        match = V8_TAG.fullmatch(tag)
        if (
            not match
            or int(match.group("milestone")) != milestone
            or not _published(release)
            or not _complete_v8_assets(release, tag)
        ):
            continue
        candidates.append(release)
    return sorted(
        candidates,
        key=lambda release: (release["published_at"], release["tag_name"]),
        reverse=True,
    )


def _valid_skia_lock(lock, milestone):
    return (
        isinstance(lock, dict)
        and lock.get("schema") == 1
        and lock.get("milestone") == milestone
        and lock.get("skia_release_tag") == f"chrome/m{milestone}"
        and bool(SHA40.fullmatch(lock.get("built_skia", "")))
        and bool(SHA40.fullmatch(lock.get("built_dawn", "")))
    )


def _valid_v8_metadata(metadata, milestone, tag, skia_lock, canonical=False):
    match = V8_TAG.fullmatch(tag)
    if not isinstance(metadata, dict) or metadata.get("schema") != 1:
        return False
    if not canonical and not match:
        return False
    if canonical:
        manifests = metadata.get("manifests") or []
        versions = {row.get("v8_version") for row in manifests}
        revision = (metadata.get("pair") or {}).get("v8", "")
        if (len(versions) != 1 or not SHA40.fullmatch(revision)
                or not all(isinstance(v, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){2,3}", v)
                           for v in versions)):
            return False
        suffix = f"m{milestone}-{versions.pop()}-{revision[:12]}"
    else:
        suffix = tag.removeprefix("v8-")
    expected_assets = {f"v8-{platform}-{suffix}.zip" for platform in PLATFORMS}
    if set(metadata.get("assets", [])) != expected_assets:
        return False
    pair = metadata.get("pair")
    if not isinstance(pair, dict):
        return False
    if not (
        pair.get("source") == ("chromium-stable-release-deps" if canonical
                               else "chromium-milestone-branch-deps")
        and pair.get("pair_kind") == "chromium-milestone"
        and pair.get("this_artifact") == "v8"
        and pair.get("milestone") == milestone
        and pair.get("skia_release_tag") == skia_lock.get("pair_release_tag", f"chrome/m{milestone}")
        and pair.get("validated_skia_release") == pair["skia_release_tag"]
        and pair.get("built_skia") == skia_lock["built_skia"]
        and pair.get("built_dawn") == skia_lock["built_dawn"]
        and pair.get("built_revision") == pair.get("v8")
        and bool(SHA40.fullmatch(pair.get("v8", "")))
        and (canonical or pair["v8"].startswith(match.group("revision")))
    ):
        return False
    manifests = metadata.get("manifests")
    return (
        isinstance(manifests, list)
        and len(manifests) == len(PLATFORM_ARCHES)
        and {(item.get("platform"), item.get("arch")) for item in manifests}
        == PLATFORM_ARCHES
        and all(item.get("pair") == pair for item in manifests)
        and all(
            isinstance(item.get("consumer_defines"), list)
            and bool(item["consumer_defines"])
            and all(
                isinstance(define, str) and define
                for define in item["consumer_defines"]
            )
            for item in manifests
        )
    )


def _canonical_assets_match(release, metadata, lock_asset):
    pair = metadata["pair"]
    if (pair.get("skia_lock_digest") != lock_asset["digest"]
            or not all(SHA40.fullmatch(pair.get(key, "")) for key in (
                "chromium_revision", "chromium_deps_blob"))
            or not re.fullmatch(rf"{pair['milestone']}(?:\.[0-9]+){{3}}", pair.get("chrome_version", ""))):
        return False
    assets = {a["name"]: a.get("digest") for a in release["assets"]}
    required = {"release-metadata.json"}
    archive_digests = metadata.get("archive_digests", {})
    if set(archive_digests) != set(metadata["assets"]):
        return False
    for archive in metadata["assets"]:
        if assets.get(archive) != archive_digests[archive]:
            return False
        provenance = metadata.get("provenance", {}).get(archive, {})
        required.add(archive)
        for key in ("toolchain_receipt", "legal_manifest"):
            filename = provenance.get(key, "")
            digest = re.search(r"\.sha256-([0-9a-f]{64})\.json$", filename)
            if (not filename.startswith(archive.removesuffix(".zip") + ".")
                    or not digest or assets.get(filename) != "sha256:" + digest[1]):
                return False
        prefix = archive.removesuffix(".zip") + ".provenance-attestation.sha256-"
        bundles = [name for name in assets if name.startswith(prefix)]
        if len(bundles) != 1 or assets[bundles[0]] != "sha256:" + bundles[0].removeprefix(prefix).removesuffix(".sigstore.json"):
            return False
    return all(DIGEST.fullmatch(assets.get(name) or "") for name in required)


def _provisional_line(milestone):
    return (
        f"**Matched V8 release:** [V8 builds for M{milestone}]"
        f"(https://github.com/{V8_REPO}/releases?q=v8-m{milestone})"
    )


def _exact_line(milestone, tag):
    return (
        f"**Matched V8 release:** [M{milestone} matched V8: {tag}]"
        f"(https://github.com/{V8_REPO}/releases/tag/{tag})"
    )


def _reconciled_line_pattern(milestone):
    tag = (
        rf"v8-m{milestone}(?:-r[1-9][0-9]*|-[0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]+)?-"
        rf"[0-9a-f]{{12}})?"
    )
    return re.compile(
        rf"^\*\*Matched V8 release:\*\* \[M{milestone} matched V8: "
        rf"(?P<tag>{tag})\]"
        rf"\(https://github\.com/{re.escape(V8_REPO)}/releases/tag/"
        rf"(?P=tag)\)$",
        re.MULTILINE,
    )


def updated_body(body, milestone, v8_tag):
    """Replace only a link owned by this producer; preserve all other notes."""
    if _reconciled_line_pattern(milestone).search(body):
        return None
    provisional = _provisional_line(milestone)
    lines = body.splitlines(keepends=True)
    if sum(line.startswith("**Matched V8 release:**") for line in lines) != 1:
        return None
    for index, line in enumerate(lines):
        if line.rstrip("\r\n") == provisional:
            lines[index] = _exact_line(milestone, v8_tag) + line[len(provisional):]
            return "".join(lines)
    return None


def _embedded_json(asset):
    return asset.get("data")


def plan_updates(skia_releases, v8_releases, load_skia_json=_embedded_json,
                 load_v8_json=_embedded_json):
    updates = []
    for release in skia_releases:
        tag = release.get("tag_name", "")
        match = SKIA_TAG.fullmatch(tag)
        if not match or not _published(release):
            continue
        milestone = int(match.group("milestone"))
        lock_asset = _asset(release, "skia-release-lock.json")
        lock = load_skia_json(lock_asset) if lock_asset else None
        if not _valid_skia_lock(lock, milestone):
            continue
        exact = _reconciled_line_pattern(milestone).search(release.get("body") or "")
        canonical = lock.get("pair_policy") == "chrome-stable-v1"
        if canonical:
            if lock.get("pair_release_tag") != tag or not DIGEST.fullmatch(lock_asset.get("digest") or ""):
                continue
            successor = match["successor"]
            target = f"v8-m{milestone}" + (f"-r{successor}" if successor else "")
            candidates = [r for r in v8_releases if r["tag_name"] == target and _published(r)]
        elif not match["successor"]:
            candidates = _canonical_v8_candidates(v8_releases, milestone)
        else:
            continue
        if exact:
            candidates = [r for r in candidates if r["tag_name"] == exact["tag"]]
        verified = []
        for candidate in candidates:
            metadata_asset = _asset(candidate, "release-metadata.json")
            if not metadata_asset:
                continue
            metadata = load_v8_json(metadata_asset)
            if not _valid_v8_metadata(metadata, milestone, candidate["tag_name"], lock, canonical):
                continue
            if canonical and not _canonical_assets_match(candidate, metadata, lock_asset):
                continue
            verified.append(candidate)
        if exact:
            if len(verified) != 1:
                print(f"{tag}: existing link requires verification ({exact['tag']}); preserving it.")
            continue
        if len(verified) != 1:
            if verified:
                print(f"{tag}: ambiguous verified V8 releases; leaving the current notes intact.")
            continue
        v8_release, = verified
        body = updated_body(release.get("body") or "", milestone, v8_release["tag_name"])
        if body is not None:
            updates.append({
                "id": release["id"],
                "tag_name": tag,
                "v8_tag": v8_release["tag_name"],
                "body": body,
            })
    return sorted(updates, key=lambda update: update["tag_name"])


def _gh_json(*args, input_data=None):
    completed = subprocess.run(
        ["gh", *args],
        check=True,
        input=None if input_data is None else json.dumps(input_data),
        stdout=subprocess.PIPE,
        text=True,
    )
    return json.loads(completed.stdout) if completed.stdout.strip() else None


def _list_releases(repo):
    pages = _gh_json(
        "api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100"
    )
    return [release for page in pages for release in page]


def _load_asset_json(repo, asset):
    raw = subprocess.check_output([
        "gh", "api", "-H", "Accept: application/octet-stream",
        f"repos/{repo}/releases/assets/{asset['id']}",
    ])
    if asset.get("digest") and asset["digest"] != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise ValueError(f"Release asset {asset['id']} failed digest verification")
    return json.loads(raw)


def reconcile(skia_repo, v8_repo, dry_run=False):
    updates = plan_updates(
        _list_releases(skia_repo),
        _list_releases(v8_repo),
        load_skia_json=lambda asset: _load_asset_json(skia_repo, asset),
        load_v8_json=lambda asset: _load_asset_json(v8_repo, asset),
    )
    for update in updates:
        action = "Would update" if dry_run else "Updating"
        print(f"{action} {update['tag_name']} -> {update['v8_tag']}")
        if not dry_run:
            endpoint = f"repos/{skia_repo}/releases/{update['id']}"
            current = _gh_json("api", endpoint)
            fresh = plan_updates(
                [current], _list_releases(v8_repo),
                load_skia_json=lambda asset: _load_asset_json(skia_repo, asset),
                load_v8_json=lambda asset: _load_asset_json(v8_repo, asset),
            )
            if not fresh or fresh[0]["tag_name"] != update["tag_name"] or fresh[0]["v8_tag"] != update["v8_tag"]:
                continue
            result = _gh_json(
                "api", "--method", "PATCH", endpoint, "--input", "-",
                input_data={"body": fresh[0]["body"]},
            )
            if result.get("body") != fresh[0]["body"]:
                raise ValueError(f"Could not verify notes update for {update['tag_name']}")
    if not updates:
        print("No Skia release-note changes planned.")
    return updates


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skia-repo", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--v8-repo", default=V8_REPO)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.skia_repo:
        parser.error("--skia-repo or GITHUB_REPOSITORY is required")
    reconcile(args.skia_repo, args.v8_repo, args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
