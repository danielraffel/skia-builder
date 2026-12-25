#!/usr/bin/env python3
"""Put the license texts a legal manifest names inside its archive, and check them.

    archive_licenses.py pack <zip> --manifest <manifest> --source-root <skia> \\
        --toolchain-root <emsdk>/upstream
    archive_licenses.py check <zip> [--manifest <manifest>]

``pack`` takes an exhaustive manifest of the archive without license files,
reads each license it names from the build's own checkouts, the files those
texts refer to and the licenses of the WebGPU and Emscripten headers that were
compiled in, and appends them with an index.  Adding files changes the archive,
so the manifest a release publishes is written afterwards.  ``check`` without
``--manifest`` proves only that the archive agrees with its own index.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import posixpath
import re
import sys
import zipfile
from collections import defaultdict
from pathlib import Path, PurePosixPath

LICENSE_DIR = "build/wasm-graphite-webgpu/licenses/"
INDEX = LICENSE_DIR + "index.json"
INDEX_SCHEMA = "skia-builder.license-index.v1"
# Headers compiled from the emsdk and its WebGPU port, which the manifest gives no license.
DAWN_HEADERS = "emdawnwebgpu_pkg"
DAWN_LICENSE = "source:third_party/externals/dawn/LICENSE"
EMSCRIPTEN_LICENSE = "toolchain:emscripten/LICENSE"
# The comment that opens the compiled webgpu.h; no license file in the port holds it.
WEBGPU_NOTICE = "toolchain:webgpu-headers/NOTICE"
HEADER_LICENSES = (DAWN_LICENSE, EMSCRIPTEN_LICENSE, WEBGPU_NOTICE)

# A license refers to a file by a backticked relative path or a Markdown link
# without a URL scheme.  Every such name must resolve.  Plain prose is not read.
BACKTICK_RE = re.compile(r"`([\w./-]+)`")
PATH_RE = re.compile(r".*/.*|.*\.[A-Za-z]\w*")
LINK_RE = re.compile(r"\]\(\s*<?([^)\s>]+)")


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


def references(license_id: str, text: str) -> list[str]:
    """Ids of the files a license text refers to, relative to its own directory."""
    names = [name for name in BACKTICK_RE.findall(text) if PATH_RE.fullmatch(name)]
    names += [link.partition("#")[0] for link in LINK_RE.findall(text)
              if not link.startswith("#") and not re.match(r"[A-Za-z][\w+.-]*:", link)]
    label, _, rel = license_id.partition(":")
    found = set()
    for name in names:
        if name.startswith("/") or ".." in name.split("/"):
            raise ValueError(f"license {license_id} refers to {name}, which is outside its component")
        found.add(f"{label}:{posixpath.normpath(posixpath.join(posixpath.dirname(rel), name))}")
    return sorted(found - {license_id})


def covering(manifest: dict) -> dict[str, set[str]]:
    """Which packaged files each license governs, per the manifest."""
    covers: dict[str, set[str]] = defaultdict(set)
    for row in manifest["zip_members"]:
        name = row["name"]
        if name.startswith(LICENSE_DIR):
            continue
        static = row["kind"] == "static-archive"
        for license_id in (manifest["static_archives"][name] if static else row)["licenses"]:
            covers[license_id].add(name)
    return covers


def webgpu_header(manifest: dict) -> str:
    """The compiled webgpu.h.  This archive always has one, so a renamed port fails here."""
    found = [path for path in manifest.get("toolchain_inputs") or {}
             if DAWN_HEADERS in PurePosixPath(path).parts and path.endswith("/webgpu/webgpu.h")]
    if len(found) != 1:
        raise ValueError(f"expected one compiled webgpu/webgpu.h under {DAWN_HEADERS}, found {len(found)}")
    return found[0]


def webgpu_notice(manifest: dict, emscripten: Path) -> bytes:
    """The opening comment of the compiled webgpu.h, unchanged."""
    header = webgpu_header(manifest)
    if not Path(header).is_relative_to(emscripten.resolve()):
        raise ValueError(f"{header} was not compiled from {emscripten}")
    data = Path(header).read_bytes() if Path(header).is_file() else b""
    if hashlib.sha256(data).hexdigest() != manifest["toolchain_inputs"][header]:
        raise ValueError(f"{header} is not the file that was compiled")
    notice = re.match(rb"(?://[^\n]*\n)*", data)[0]
    if (b"Copyright" not in notice or b"Redistribution" not in notice
            or b"copyright" in data[len(notice):].lower()):
        raise ValueError(f"{header} does not open with its whole license notice")
    return notice


def read_license(license_id: str, manifest: dict, roots: dict[str, Path], within: str) -> bytes | None:
    """The text's bytes, or None when it is not a file inside ``within`` of its checkout."""
    label, _, rel = license_id.partition(":")
    if label not in roots:
        raise ValueError(f"no checkout to read license {license_id} from")
    if license_id == WEBGPU_NOTICE:
        return webgpu_notice(manifest, roots[label] / "emscripten")
    path = roots[label] / rel
    if not path.is_file() or not path.resolve().is_relative_to((roots[label] / within).resolve()):
        return None
    return path.read_bytes()


def complete(manifest: dict, roots: dict[str, Path]) -> None:
    """Add the header licenses and the referred files, which no source file's ancestry names."""
    def add(license_id: str, within: str, missing: str) -> None:
        data = read_license(license_id, manifest, roots, within)
        if data is None:
            raise ValueError(missing)
        manifest["licenses"].setdefault(license_id, {"sha256": hashlib.sha256(data).hexdigest(),
                                                     "text": data.decode("utf-8", errors="replace")})

    for license_id in HEADER_LICENSES:
        add(license_id, posixpath.dirname(license_id.partition(":")[2]),
            f"license {license_id} of the compiled headers is not in its checkout")
    for row in manifest["static_archives"].values():
        row["licenses"] = sorted({*row["licenses"], *HEADER_LICENSES})
    for license_id in sorted(covering(manifest)):
        within = posixpath.dirname(license_id.partition(":")[2])
        for ref in references(license_id, manifest["licenses"][license_id]["text"]):
            add(ref, within, f"license {license_id} refers to {ref}, which is not a file in its checkout")


def build_index(manifest: dict) -> dict:
    """Which license file covers which packaged file, and which files each refers to."""
    covers = covering(manifest)
    rows: dict[str, dict] = {}

    def row_for(license_id: str, component: str) -> dict:
        return rows.setdefault(license_id, {
            "id": license_id, "component": component, "file": member_path(license_id)[len(LICENSE_DIR):],
            "sha256": manifest["licenses"][license_id]["sha256"], "covers": set()})

    for license_id in sorted(covers):
        label, _, rel = license_id.partition(":")
        component = PurePosixPath(rel).parent.as_posix()
        if component == ".":
            component = {"source": "skia", "builder": "skia-builder"}.get(label, label)
        row = row_for(license_id, component)
        row["covers"] |= covers[license_id]
        row["refers_to"] = references(license_id, manifest["licenses"][license_id]["text"])
        for ref in row["refers_to"]:
            if ref not in manifest["licenses"]:
                raise ValueError(f"the manifest has no entry for {ref}, which license {license_id} refers to")
            row_for(ref, component)["covers"] |= covers[license_id]
    return {"schema": INDEX_SCHEMA, "licenses": [{**row, "covers": sorted(row["covers"])}
                                                 for _, row in sorted(rows.items())]}


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pack(archive: Path, manifest: dict, roots: dict[str, Path]) -> int:
    if manifest.get("exhaustive") is not True or manifest["archive"]["sha256"] != file_sha256(archive):
        raise ValueError("packing needs an exhaustive manifest of this exact archive")
    manifest = copy.deepcopy(manifest)
    complete(manifest, roots)
    index = build_index(manifest)
    entries = {}
    for row in index["licenses"]:
        data = read_license(row["id"], manifest, roots, ".")
        if data is None or hashlib.sha256(data).hexdigest() != row["sha256"]:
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
    problems += [f"the archive has no {license_id}, which its compiled headers need"
                 for license_id in HEADER_LICENSES if member_path(license_id) not in digests]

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
        # Read the packed texts again, so a file dropped along with its index row still shows.
        for name, row in sorted(listed.items()):
            if "refers_to" not in row or name not in files:
                continue
            try:
                refs = references(row["id"], files[name].decode("utf-8", errors="replace"))
                problems += [f"license {row['id']} refers to {ref}, which the archive does not contain"
                             for ref in refs if member_path(ref) not in digests]
                if refs != row["refers_to"]:
                    problems.append(f"the index misstates what license {row['id']} refers to")
            except (ValueError, KeyError) as error:
                problems.append(str(error))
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
        webgpu_header(manifest)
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
    parser.add_argument("--toolchain-root", type=Path, help="the active emsdk's upstream directory (pack)")
    parser.add_argument("--builder-root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(args.manifest.read_bytes()) if args.manifest else None
        if args.command == "pack":
            if None in (manifest, args.source_root, args.toolchain_root):
                parser.error("pack needs --manifest, --source-root and --toolchain-root")
            count = pack(args.archive, manifest, {"source": args.source_root, "builder": args.builder_root,
                                                  "toolchain": args.toolchain_root})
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
