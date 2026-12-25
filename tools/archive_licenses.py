#!/usr/bin/env python3
"""Put the license texts a legal manifest names inside its archive, and check them.

    archive_licenses.py pack <zip> --manifest <manifest> --source-root <skia>
    archive_licenses.py check <zip> [--manifest <manifest>]

``pack`` takes an exhaustive manifest of the archive without license files,
reads each license it names from the build's own checkouts and appends it
with an index.  Adding files changes the archive, so the manifest a release
publishes is written afterwards.  ``check`` without ``--manifest`` proves only
that the archive agrees with its own index.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import zipfile
from collections import defaultdict
from pathlib import Path, PurePosixPath

LICENSE_DIR = "build/wasm-graphite-webgpu/licenses/"
INDEX = LICENSE_DIR + "index.json"
INDEX_SCHEMA = "skia-builder.license-index.v1"


def member_path(license_id: str) -> str:
    """``source:a/b/LICENSE`` -> ``<dir>source/a/b/LICENSE``; unique because ids are."""
    label, _, rel = license_id.partition(":")
    parts = [label, *rel.split("/")]
    if any(part in ("", ".", "..") or "\\" in part for part in parts):
        raise ValueError(f"license id {license_id!r} is not a relative path")
    return LICENSE_DIR + "/".join(parts)


def license_id_for(name: str) -> str:
    label, _, rel = name[len(LICENSE_DIR):].partition("/")
    return f"{label}:{rel}"


def build_index(manifest: dict) -> dict:
    """Which license file covers which packaged file, per the manifest."""
    covers: dict[str, set[str]] = defaultdict(set)
    for row in manifest["zip_members"]:
        name = row["name"]
        if name.startswith(LICENSE_DIR):
            continue
        static = row["kind"] == "static-archive"
        for license_id in (manifest["static_archives"][name] if static else row)["licenses"]:
            covers[license_id].add(name)
    rows = []
    for license_id in sorted(covers):
        label, _, rel = license_id.partition(":")
        component = PurePosixPath(rel).parent.as_posix()
        if component == ".":
            component = {"source": "skia", "builder": "skia-builder"}.get(label, label)
        rows.append({"id": license_id, "component": component,
                     "file": member_path(license_id)[len(LICENSE_DIR):],
                     "sha256": manifest["licenses"][license_id]["sha256"],
                     "covers": sorted(covers[license_id])})
    return {"schema": INDEX_SCHEMA, "licenses": rows}


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pack(archive: Path, manifest: dict, roots: dict[str, Path]) -> int:
    if manifest.get("exhaustive") is not True or manifest["archive"]["sha256"] != file_sha256(archive):
        raise ValueError("packing needs an exhaustive manifest of this exact archive")
    index = build_index(manifest)
    entries = {}
    for row in index["licenses"]:
        label, _, rel = row["id"].partition(":")
        if label not in roots:
            raise ValueError(f"no checkout to read license {row['id']} from")
        data = (roots[label] / rel).read_bytes()
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise ValueError(f"license {row['id']} in the checkout differs from the manifest")
        entries[member_path(row["id"])] = data
    entries[INDEX] = (json.dumps(index, sort_keys=True, indent=1) + "\n").encode()
    with zipfile.ZipFile(archive, "a") as bundle:
        if any(name.startswith(LICENSE_DIR) for name in bundle.namelist()):
            raise ValueError(f"archive already has files under {LICENSE_DIR}")
        for name, data in sorted(entries.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system, info.external_attr = 3, 0o100644 << 16
            bundle.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
    return len(index["licenses"])


def check(archive: Path, manifest: dict | None = None) -> list[str]:
    """Every reason the archive does not carry the license texts it should."""
    problems = []
    with zipfile.ZipFile(archive) as bundle:
        names = [info.filename for info in bundle.infolist() if not info.is_dir()]
        if len(names) != len(set(names)):
            problems.append("archive has duplicate member names")
        files = {name: bundle.read(name) for name in names if name.startswith(LICENSE_DIR)}
    index_data = files.pop(INDEX, None)
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    if not files:
        problems.append(f"there are no license files under {LICENSE_DIR}")

    index = None
    if index_data is None:
        problems.append(f"the license index {INDEX} is missing")
    else:
        try:
            index = json.loads(index_data)
            listed = {LICENSE_DIR + row["file"]: row for row in index["licenses"]}
            covered = {name for row in listed.values() for name in row["covers"]}
        except (ValueError, KeyError, TypeError):
            problems.append(f"the license index {INDEX} is not readable")
            index = None
    if index is not None:
        for name, row in sorted(listed.items()):
            if name not in digests:
                problems.append(f"the index names {name}, which the archive does not contain")
            elif digests[name] != row.get("sha256"):
                problems.append(f"{name} does not match the sha256 in the index")
        problems += [f"{name} is not in the license index" for name in sorted(set(files) - set(listed))]
        content = {name for name in names if not name.startswith(LICENSE_DIR)}
        problems += [f"the index names no license for {name}" for name in sorted(content - covered)]
        problems += [f"the index covers {name}, which the archive does not contain"
                     for name in sorted(covered - content)]

    if manifest is None:
        return problems
    recorded = manifest.get("archive") or {}
    if recorded.get("sha256") != file_sha256(archive) or recorded.get("name") != archive.name:
        problems.append("the manifest does not belong to this archive")
    try:
        expected = build_index(manifest)
    except (KeyError, TypeError, ValueError) as error:
        return problems + [f"the manifest cannot be indexed: {error!r}"]
    for row in expected["licenses"]:
        name = LICENSE_DIR + row["file"]
        if name not in digests:
            problems.append(f"no license text for {row['id']}")
        elif digests[name] != row["sha256"]:
            problems.append(f"license text for {row['id']} differs from the manifest's sha256")
    if index is not None and index != expected:
        problems.append("the license index disagrees with the manifest")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("pack", "check"))
    parser.add_argument("archive", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--source-root", type=Path, help="Skia checkout (pack)")
    parser.add_argument("--builder-root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(args.manifest.read_bytes()) if args.manifest else None
        if args.command == "pack":
            if manifest is None or args.source_root is None:
                parser.error("pack needs --manifest and --source-root")
            count = pack(args.archive, manifest, {"source": args.source_root, "builder": args.builder_root})
            print(f"archive-licenses: added {count} license files to {args.archive}")
            return 0
        problems = check(args.archive, manifest)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
        problems = [str(error)]
    for problem in problems:
        print(f"archive-licenses: {problem}", file=sys.stderr)
    if not problems:
        proved = ("carries the license texts its manifest names" if args.manifest
                  else "agrees with its own license index")
        print(f"archive-licenses: {args.archive.name} {proved}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
