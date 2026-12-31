#!/usr/bin/env python3
"""Reject Android renderer ZIPs with builder paths, before any debug stripping."""

import argparse
import os
from pathlib import Path
import re
import runpy
import zipfile

from archive_cell import cell_for_archive

ROOT = Path(__file__).resolve().parents[1]


def check_archive(path: Path, ndk: Path) -> None:
    cell = cell_for_archive(path.name)
    if cell["platform"] != "android" or cell["variant"] != "gpu":
        raise ValueError("expected an Android GPU archive")
    abi, = cell["architectures"]
    builder = runpy.run_path(str(ROOT / "build-skia.py"))
    build = builder["SkiaBuildScript"]()
    lib = build.get_lib_dir("android", abi).relative_to(ROOT)
    expected = {str(lib / cell["configuration"] / name)
                for name in builder["LIBS"]["android"] + builder["GPU_LIBS"]["android"]}
    summary = str(lib / "gn_args.txt")
    roots = [ROOT, ndk, Path.home()]
    roots.extend(Path(os.environ[key]) for key in ("GITHUB_WORKSPACE", "RUNNER_TEMP", "ANDROID_HOME")
                 if os.environ.get(key))
    needles = {os.fsencode(form) for root in roots for form in (root.absolute(), root.resolve())
               if form != Path("/")}
    needles.update((b"/home/", b"/Users/", b"/tmp/", b"/var/folders/", b"/usr/local/lib/android/"))
    # Skia headers use relative include/private/... names. Catch absolute
    # /private/ roots separately, and apply the raw runtime check to Dawn.
    private_root = re.compile(rb"(?<![A-Za-z0-9_./-])/private/")

    def has_builder_path(data: bytes) -> bool:
        return any(p in data for p in needles) or (b"/private/" in data and bool(private_root.search(data)))

    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("duplicate archive member")
        actual = {name for name in names if name.endswith(".a")}
        if actual != expected:
            raise ValueError(f"unexpected or missing Android libraries: {sorted(expected ^ actual)}")
        if summary not in names:
            raise ValueError("missing Android GN summary")
        for item in archive.infolist():
            if has_builder_path(os.fsencode(item.filename)):
                raise ValueError("builder path in member name")
            if item.is_dir():
                continue
            data = archive.read(item)
            if item.filename in expected and (not data.startswith(b"!<arch>\n") or len(data) <= 8):
                raise ValueError(f"missing static archive data in {item.filename}")
            if item.filename == summary and not data.strip():
                raise ValueError("empty Android GN summary")
            if (has_builder_path(data)
                    or (item.filename.endswith("/libdawn_combined.a") and b"/private/" in data)):
                raise ValueError(f"builder path in {item.filename}")
    print(f"{path.name}: zero builder paths across {len(expected)} libraries and packaged files")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--ndk", type=Path, required=True)
    args = parser.parse_args()
    try:
        check_archive(args.archive, args.ndk)
    except (ValueError, OSError, zipfile.BadZipFile) as error:
        parser.error(str(error))
