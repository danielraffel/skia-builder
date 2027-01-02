#!/usr/bin/env python3
"""Put the license texts a legal manifest names inside its archive, and check them.

    archive_licenses.py pack <zip> --manifest <manifest> --source-root <skia> \\
        --toolchain-root <emsdk>/upstream
    archive_licenses.py check <zip> [--manifest <manifest> \\
        [--source-root <skia> --toolchain-root <emsdk>/upstream]]

Both take ``--out-dir ARCH=<ninja dir>`` when the build compiles files it generates.

``pack`` takes an exhaustive manifest of the archive without license files,
reads each license it names from the build's own checkouts, the files those
texts refer to and the licenses of headers that carry their own terms, and
appends them with an index and a NOTICES file of every copyright line in the
compiled and shipped files.  Adding files changes the archive, so the manifest
a release publishes is written afterwards.  ``check`` without ``--manifest``
proves only that the archive agrees with its own index.  With the two roots it
also reads the files again and looks for each copyright line in the packed texts.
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
SIMD_LICENSE_DIR = "build/wasm-graphite-webgpu-simd/licenses/"


def license_dir(archive: Path) -> str:
    if archive.name in ("skia-build-wasm-wasm32-graphite-webgpu-simd-release.zip",
                         "skia-build-wasm-wasm32-graphite-webgpu-simd-debug.zip"):
        return SIMD_LICENSE_DIR
    return LICENSE_DIR


INDEX_SCHEMA = "skia-builder.license-index.v1"
# No license file near these headers holds their terms, so the archive always needs these too.
DAWN_LICENSE = "source:third_party/externals/dawn/LICENSE"
EMSCRIPTEN_LICENSE = "toolchain:emscripten/LICENSE"
APACHE_LICENSE = "headers:apache-2.0/LICENSE"
APACHE_SOURCE = "source:third_party/externals/wuffs/LICENSE"
APACHE_SPDX_RE = re.compile(rb"SPDX-License-Identifier:[ \t]*Apache-2\.0[ \t]*(?:\*/)?\r?$", re.MULTILINE)
# Texts copied from the comments of the files themselves:
# id -> (copyright line that marks a file, words of the full terms, words that only name the license)
COMMENT_LICENSES = {
    "headers:webgpu/NOTICE": (rb'Copyright[^\n]*"WebGPU native" developers', b"Redistribution and use", None),
    # ICU's own files say "Unicode, Inc. and others" and have ICU's LICENSE beside them.
    "headers:unicode/NOTICE": (rb"Copyright[^\n]*Unicode, Inc(?!\. and others)", b"Permission is hereby granted", None),
    "headers:khronos/NOTICE": (rb"Copyright[^\n]*(?:Khronos Group|Valve Corporation|LunarG)",
                               b"Permission is hereby granted", b"License: MIT"),
}
COMMENT_RE = re.compile(rb"/\*.*?\*/|(?:[ \t]*//[^\n]*\n)+", re.DOTALL)
HEADER_LICENSES = (DAWN_LICENSE, EMSCRIPTEN_LICENSE, APACHE_LICENSE, *COMMENT_LICENSES)
# The folder webgpu.h came from when this was written. Another one is reported, not refused.
WEBGPU_PORT = "emdawnwebgpu_pkg"
NOTICES = "files:NOTICES"
REQUIRED = (*HEADER_LICENSES, NOTICES)
COPYRIGHT_RE = re.compile(r"copyright[:,]?\s*(?:\(c\)|©|\(?(?:19|20)\d\d|the\s.*\bauthors)|(?:\(c\)|©)\s*(?:19|20)\d\d"
                          r"|(?-i:\b[Cc]opyright[:,]?\s+(?:by\s+)?(?!Notice|Owner|Holder)[A-Z]\w)", re.IGNORECASE)
# A line that looks like a notice in a form COPYRIGHT_RE does not know stops the pack.
SUSPECT_RE = re.compile(r"©|copyright.*\b(?:19|20)\d\d\b|\b(?:19|20)\d\d\b.*copyright", re.IGNORECASE)
# A comment that adds a grant of its own is copied whole, not only its copyright line.
OWN_GRANT_RE = re.compile(rb"patent[\s*/#]+licen[sc]e", re.IGNORECASE)
SPDX_RE = re.compile(rb"SPDX-License-Identifier:[ \t]*([\w.() +-]*[\w)+])")
# The only license names a file may state, and how each is met.
LLVM_EXCEPTION = "Apache-2.0 WITH LLVM-exception"
KNOWN_SPDX = {
    "Apache-2.0": "packed",
    LLVM_EXCEPTION: "the exception frees object code, but not a header shipped as a file",
}
# Holders of toolchain headers that state no license name -> the packed text for them.
TOOLCHAIN_HOLDERS = {"The Dawn & Tint Authors": DAWN_LICENSE, "The Emscripten Authors": EMSCRIPTEN_LICENSE}
# Lines that match COPYRIGHT_RE but are not notices for the file: words of the line -> reason.
NOT_NOTICES = {
    "How to Optimize for the Pentium Processors": "libjpeg-turbo cites a book",
}

# A license refers to a file by a backticked relative path or a Markdown link
# without a URL scheme.  Every such name must resolve.  Plain prose is not read.
BACKTICK_RE = re.compile(r"`([\w./-]+)`")
PATH_RE = re.compile(r".*/.*|.*\.[A-Za-z]\w*")
LINK_RE = re.compile(r"\]\(\s*<?([^)\s>]+)")
# These texts are named only in the source files.
REFERRED = {"source:third_party/externals/libwebp/COPYING": ("PATENTS",)}


def member_path(license_id: str, directory: str = LICENSE_DIR) -> str:
    """``source:a/b/LICENSE`` -> ``<dir>source/a/b/LICENSE``; unique because ids are."""
    label, _, rel = license_id.partition(":")
    parts = [label, *rel.split("/")]
    if any(part in ("", ".", "..") or "\\" in part for part in parts):
        raise ValueError(f"license id {license_id!r} is not a relative path")
    return directory + "/".join(parts)


def license_id_for(name: str) -> str:
    directory = SIMD_LICENSE_DIR if name.startswith(SIMD_LICENSE_DIR) else LICENSE_DIR
    label, _, rel = name[len(directory):].partition("/")
    return f"{label}:{rel}"


def references(license_id: str, text: str) -> list[str]:
    """Ids of the files a license text refers to, relative to its own directory."""
    names = [name for name in BACKTICK_RE.findall(text) if PATH_RE.fullmatch(name)]
    names += REFERRED.get(license_id, ())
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
        if name.startswith((LICENSE_DIR, SIMD_LICENSE_DIR)):
            continue
        static = row["kind"] == "static-archive"
        for license_id in (manifest["static_archives"][name] if static else row)["licenses"]:
            covers[license_id].add(name)
    return covers


def plain(line: str) -> str:
    """A line without its comment marks, or the quotes and escapes of a C string."""
    return re.sub(r'^[\s/*#"]+|(?:\\n)?"(?:;|[^"]*\\)?$|[\s*/]+$', "", line).strip()


def decoded(data: bytes) -> str:
    """Old sources have Latin-1 lines, where a replaced character would hide a copyright sign."""
    def line(raw: bytes) -> str:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("latin-1")

    return "".join(line(raw) for raw in data.splitlines(keepends=True))


def copyright_lines(data: bytes) -> list[str]:
    """Each copyright notice in a file as one line, with the names that follow on the next lines."""
    def indent(line: str) -> int:
        return len(line) - len(line.lstrip(" \t/*#"))

    lines = decoded(data).splitlines()
    found = []
    for number, line in enumerate(lines):
        if any(words in line for words in NOT_NOTICES):
            continue
        if not COPYRIGHT_RE.search(line):
            if SUSPECT_RE.search(line):
                raise ValueError(f"not a known form of copyright notice: {line.strip()[:200]!r}")
            continue
        text = plain(line)
        for after in lines[number + 1:]:
            # A name goes on after "by", "and", a comma or a year, or when the next line is set in.
            goes_on = re.search(r"(?:\bby|\band|,|\d)$", text) or indent(after) > indent(line) + 1
            if not goes_on or not plain(after):
                break
            text += " " + plain(after)
        found.append(text)
    return found


def file_notices(data: bytes) -> dict[str, str]:
    """A file's notices: its copyright lines, and whole comments that hold a grant of their own."""
    found = {line: line for line in copyright_lines(data)}
    for comment in COMMENT_RE.findall(data):
        if OWN_GRANT_RE.search(comment) and copyright_lines(comment):
            text = decoded(comment)
            # Such comments differ only in the title above the copyright line.
            found[text[COPYRIGHT_RE.search(text).start():]] = text
    return found


def governing(file_id: str, data: bytes, manifest: dict, needs: dict[str, set[str]]) -> str:
    """What a file's notice is listed under: packed texts, or the license name the file states."""
    if file_id in needs:
        return ", ".join(member_path(name)[len(LICENSE_DIR):] for name in sorted(needs[file_id]))
    if file_id in manifest["files"]:
        return ", ".join(member_path(name)[len(LICENSE_DIR):] for name in manifest["files"][file_id]["licenses"])
    stated = SPDX_RE.search(data)
    if stated:
        return f"{stated[1].decode()}, as the file states"
    named = {next((text for holder, text in TOOLCHAIN_HOLDERS.items() if holder in line), "")
             for line in copyright_lines(data)}
    if len(named) != 1 or "" in named:
        raise ValueError(f"{file_id} has a copyright notice but no license this tool knows")
    return member_path(named.pop())[len(LICENSE_DIR):]


def notices(inputs: dict[str, bytes], manifest: dict, needs: dict[str, set[str]], roots: dict[str, Path]) -> bytes:
    """Every distinct notice with its license and one file that has it."""
    found: dict[tuple[str, str], tuple[str, str]] = {}
    shipped = {row.get("origin") for row in manifest["zip_members"]}
    for file_id, data in sorted(inputs.items()):
        example = file_id
        if file_id not in manifest["files"]:
            example = f"toolchain:{Path(file_id).relative_to(roots['toolchain'].resolve()).as_posix()}"
        for name in sorted({stated.decode() for stated in SPDX_RE.findall(data)}):
            if name not in KNOWN_SPDX:
                raise ValueError(f"{file_id} states the license {name}, which this tool does not know")
            if name == LLVM_EXCEPTION and file_id in shipped:
                raise ValueError(f"{file_id} is shipped under {name}, which is not packed")
        try:
            own = file_notices(data)
        except ValueError as error:
            raise ValueError(f"{file_id}: {error}") from None
        license_name = governing(file_id, data, manifest, needs) if own else ""
        for same, text in own.items():
            found.setdefault((license_name, same), (text, example))
    entries = [f"{text}\n    License: {license_name}\n    Example: {example}\n"
               for (license_name, _), (text, example) in sorted(found.items())]
    return "\n".join(["Copyright notices in the files this archive was compiled from or ships.\n", *entries]).encode()


def missing_notices(inputs: dict[str, bytes], texts: list[bytes]) -> list[str]:
    """Notices of the files that no packed text contains."""
    def words(text: str) -> str:
        return " " + " ".join(re.findall(r"\w+", text.lower())) + " "

    packed = "".join(words(text.decode("utf-8", errors="replace")) for text in texts)
    absent = {text: file_id for file_id, data in sorted(inputs.items(), reverse=True)
              for text in file_notices(data) if words(text) not in packed}
    return [f"no packed text contains {text[:200]!r} from {file_id}" for text, file_id in sorted(absent.items())]


def input_files(manifest: dict, roots: dict[str, Path]) -> dict[str, bytes]:
    """Every compiled or shipped file by manifest id, as the build read it."""
    found = {}
    recorded = {file_id: row["sha256"] for file_id, row in manifest["files"].items()}
    for file_id, digest in {**recorded, **manifest["toolchain_inputs"]}.items():
        label, _, rel = file_id.rpartition(":")  # generated files are generated:<arch>:<path>
        if file_id in recorded and label not in roots:
            raise ValueError(f"no checkout to read {file_id} from")
        path = roots[label] / rel if file_id in recorded else Path(file_id)
        if file_id not in recorded and not path.is_relative_to(roots["toolchain"].resolve()):
            raise ValueError(f"{file_id} was not compiled from {roots['toolchain']}")
        found[file_id] = path.read_bytes() if path.is_file() else b""
        if hashlib.sha256(found[file_id]).hexdigest() != digest:
            raise ValueError(f"{file_id} is not the file the manifest records")
    return found


def header_texts(inputs: dict[str, bytes]) -> tuple[dict[str, bytes], dict[str, set[str]]]:
    """The texts in ``COMMENT_LICENSES``, and which header licenses each marked file needs."""
    needs = {file_id: {APACHE_LICENSE} for file_id, data in inputs.items() if APACHE_SPDX_RE.search(data)}
    texts = {}
    # Khronos headers state either Apache 2.0 or MIT; the other marks always bring their own terms.
    apache = set(needs)
    for license_id, (marker, terms, name) in COMMENT_LICENSES.items():
        full, naming = set(), set()
        for file_id, data in inputs.items():
            if not re.search(marker, data) or (file_id in apache and license_id == "headers:khronos/NOTICE"):
                continue
            comments = [text for text in COMMENT_RE.findall(data) if re.search(marker, text)]
            if not comments or any(terms not in text and not (name and name in text) for text in comments):
                raise ValueError(f"{file_id} does not state the terms that {license_id} needs")
            full.update(text for text in comments if terms in text)
            naming.update(text for text in comments if terms not in text)
            needs.setdefault(file_id, set()).add(license_id)
        if len(full) != 1:
            raise ValueError(f"expected one text for {license_id} in the compiled files, found {len(full)}")
        texts[license_id] = b"\n".join(text.rstrip(b"\n") + b"\n" for text in [*full, *sorted(naming)])
    if not apache:
        raise ValueError(f"no compiled or shipped file needs {APACHE_LICENSE}")
    return texts, needs


def renamed_ports(needs: dict[str, set[str]]) -> list[str]:
    """Where the marked WebGPU headers were found, if not in the folder known by name."""
    return sorted(file_id for file_id, license_ids in needs.items()
                  if "headers:webgpu/NOTICE" in license_ids and WEBGPU_PORT not in PurePosixPath(file_id).parts)


def read_license(license_id: str, roots: dict[str, Path], within: str) -> bytes | None:
    """The file's bytes, or None when it is not a file inside ``within`` of its checkout."""
    label, _, rel = license_id.partition(":")
    if label not in roots:
        raise ValueError(f"no checkout to read license {license_id} from")
    path = roots[label] / rel
    if not path.is_file() or not path.resolve().is_relative_to((roots[label] / within).resolve()):
        return None
    return path.read_bytes()


def complete(manifest: dict, roots: dict[str, Path]) -> dict[str, bytes]:
    """Add the header licenses, notices and referred files; return the texts that are not whole files."""
    def add(license_id: str, data: bytes | None, missing: str) -> None:
        if data is None:
            raise ValueError(missing)
        manifest["licenses"].setdefault(license_id, {"sha256": hashlib.sha256(data).hexdigest(),
                                                     "text": data.decode("utf-8", errors="replace")})

    inputs = input_files(manifest, roots)
    texts, needs = header_texts(inputs)
    for path in renamed_ports(needs):
        print(f"::warning::the WebGPU headers moved: expected a folder named {WEBGPU_PORT}, found {path}. "
              "Check that their licenses are still the packed ones.", file=sys.stderr)
    texts[NOTICES] = notices(inputs, manifest, needs, roots)
    apache = read_license(APACHE_SOURCE, roots, ".") or b""
    if b"Version 2.0, January 2004" not in apache or b"END OF TERMS AND CONDITIONS" not in apache:
        raise ValueError(f"{APACHE_SOURCE} is not the full Apache 2.0 text")
    texts[APACHE_LICENSE] = apache
    for license_id in REQUIRED:
        within = posixpath.dirname(license_id.partition(":")[2])
        add(license_id, texts.get(license_id) or read_license(license_id, roots, within),
            f"license {license_id} of the compiled headers is not in its checkout")
    # A shipped file counts as compiled too when the library already has all its other licenses.
    for library in manifest["static_archives"].values():
        compiled = {license_id for file_id in needs for license_id in needs[file_id]
                    if file_id not in manifest["files"]
                    or set(manifest["files"][file_id]["licenses"]) <= set(library["licenses"])}
        library["licenses"] = sorted({*library["licenses"], DAWN_LICENSE, EMSCRIPTEN_LICENSE,
                                      NOTICES, *compiled})
    rows = [(row, row.get("origin")) for row in manifest["zip_members"]]
    for row, file_id in rows + [(row, file_id) for file_id, row in manifest["files"].items()]:
        if file_id in needs:
            row["licenses"] = sorted({*row["licenses"], *needs[file_id]})
        if file_id in inputs and copyright_lines(inputs[file_id]):
            row["licenses"] = sorted({*row["licenses"], NOTICES})
    for license_id in sorted(covering(manifest)):
        within = posixpath.dirname(license_id.partition(":")[2])
        for ref in references(license_id, manifest["licenses"][license_id]["text"]):
            add(ref, read_license(ref, roots, within),
                f"license {license_id} refers to {ref}, which is not a file in its checkout")
    return texts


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
    directory = license_dir(archive)
    index_name = directory + "index.json"
    with zipfile.ZipFile(archive) as bundle:
        if any(name.startswith((LICENSE_DIR, SIMD_LICENSE_DIR)) for name in bundle.namelist()):
            raise ValueError(f"archive already has files under {directory}")
    manifest = copy.deepcopy(manifest)
    texts = complete(manifest, roots)
    index = build_index(manifest)
    entries = {}
    for row in index["licenses"]:
        data = texts.get(row["id"]) or read_license(row["id"], roots, ".")
        if data is None or hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise ValueError(f"license {row['id']} in the checkout differs from the manifest")
        entries[member_path(row["id"], directory)] = data
    entries[index_name] = (json.dumps(index, sort_keys=True, indent=1) + "\n").encode()
    with zipfile.ZipFile(archive, "a") as bundle:
        for name, data in sorted(entries.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system, info.external_attr = 3, 0o100644 << 16
            bundle.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
    return len(index["licenses"])


def check(archive: Path, manifest: dict | None = None, roots: dict[str, Path] | None = None) -> list[str]:
    """Every reason the archive does not carry the license texts it should."""
    problems = []
    directory = license_dir(archive)
    index_name = directory + "index.json"
    with zipfile.ZipFile(archive) as bundle:
        names = [info.filename for info in bundle.infolist() if not info.is_dir()]
        if len(names) != len(set(names)):
            problems.append("archive has duplicate member names")
        other = LICENSE_DIR if directory == SIMD_LICENSE_DIR else SIMD_LICENSE_DIR
        if any(name.startswith(other) for name in names):
            problems.append(f"archive contains licenses for the wrong variant under {other}")
        files = {name: bundle.read(name) for name in names if name.startswith(directory)}
    index_data = files.pop(index_name, None)
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    if not files:
        problems.append(f"there are no license files under {directory}")
    problems += [f"the archive has no {license_id}, which its compiled headers need"
                 for license_id in REQUIRED if member_path(license_id, directory) not in digests]

    index = None
    if index_data is None:
        problems.append(f"the license index {index_name} is missing")
    else:
        try:
            index = json.loads(index_data)
            listed = {directory + row["file"]: row for row in index["licenses"]}
            covered = {name for row in listed.values() for name in row["covers"]}
        except (ValueError, KeyError, TypeError):
            problems.append(f"the license index {index_name} is not readable")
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
                             for ref in refs if member_path(ref, directory) not in digests]
                if refs != row["refers_to"]:
                    problems.append(f"the index misstates what license {row['id']} refers to")
            except (ValueError, KeyError) as error:
                problems.append(str(error))
        content = {name for name in names if not name.startswith(directory)}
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
        name = directory + row["file"]
        if name not in digests:
            problems.append(f"no license text for {row['id']}")
        elif digests[name] != row["sha256"]:
            problems.append(f"license text for {row['id']} differs from the manifest's sha256")
    if roots:
        problems += missing_notices(input_files(manifest, roots), list(files.values()))
    if index is not None and index != expected:
        problems.append("the license index disagrees with the manifest")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("pack", "check"))
    parser.add_argument("archive", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--source-root", type=Path, help="Skia checkout")
    parser.add_argument("--toolchain-root", type=Path, help="the active emsdk's upstream directory")
    parser.add_argument("--out-dir", action="append", default=[], metavar="ARCH=PATH",
                        help="ninja directory, for files the build generates")
    parser.add_argument("--builder-root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(args.manifest.read_bytes()) if args.manifest else None
        given = [args.source_root, args.toolchain_root]
        if (args.command == "pack" or any(given)) and None in (manifest, *given):
            parser.error("--manifest, --source-root and --toolchain-root go together, and pack needs them")
        roots = {"source": args.source_root, "builder": args.builder_root,
                 "toolchain": args.toolchain_root} if all(given) else None
        for arch, _, path in (value.partition("=") for value in args.out_dir if roots):
            roots[f"generated:{arch}"] = Path(path)
        if args.command == "pack":
            count = pack(args.archive, manifest, roots)
            print(f"archive-licenses: added {count} license files to {args.archive}")
            return 0
        problems = check(args.archive, manifest, roots)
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
