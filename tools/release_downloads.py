#!/usr/bin/env python3
"""Render the download guide from the files selected for publication."""

import argparse
import re
from pathlib import Path
from urllib.parse import quote

from require_wasm_archives import required_archives


TARGETS = {
    "mac-arm64-gpu-release": ("macOS", "Apple Silicon"),
    "mac-x86_64-gpu-release": ("macOS", "Intel"),
    "mac-universal-gpu-release": ("macOS", "Universal (Apple Silicon and Intel)"),
    "ios-device-arm64-gpu-release": ("iOS", "Device (arm64)"),
    "ios-simulator-arm64-x86_64-gpu-release": ("iOS", "Simulator (arm64 and x86_64)"),
    "visionos-device-arm64-gpu-release": ("Apple Vision Pro", "Device (arm64)"),
    "visionos-simulator-arm64-gpu-release": ("Apple Vision Pro", "Simulator (arm64)"),
    "win-x64-gpu-release": ("Windows", "x64 Release"),
    "win-arm64-gpu-release": ("Windows", "ARM64 Release"),
    "linux-x64-gpu-release": ("Linux", "x86_64"),
    "linux-arm64-gpu-release": ("Linux", "arm64"),
    "android-arm64-v8a-gpu-release": ("Android", "arm64-v8a"),
    "android-x86_64-gpu-release": ("Android", "x86_64"),
}

ADDITIONAL_TARGETS = {
    "win-x64-gpu-debug": (
        "Windows x64 Debug",
        "For debugging Skia or Dawn in a Windows x64 app that uses the static MSVC debug runtime (/MTd).",
    ),
    "wasm-wasm32-gpu-release": (
        "Browser · WebGL",
        "For linking a WebGL app with Emscripten. Use this if you need to support browsers without Wasm SIMD.",
    ),
    "wasm-wasm32-gpu-simd-release": (
        "Browser · WebGL with SIMD",
        "The WebGL build with vector instructions enabled. Requires a browser with Wasm SIMD support.",
    ),
    "wasm-wasm32-graphite-webgpu-release": (
        "Browser · Graphite with WebGPU",
        "For an app that uses Skia’s Graphite renderer through Dawn. Requires WebGPU in the browser.",
    ),
    "wasm-wasm32-graphite-webgpu-simd-release": (
        "Browser · Graphite with WebGPU and SIMD",
        "Requires both WebGPU and Wasm SIMD support in the browser.",
    ),
}


def render(server, repo, tag, revision, files, *, milestone=None):
    assets = {path.name for path in files}
    # Check the actual publication list after shell glob expansion. A staged
    # and attested archive can still be left out of the upload patterns.
    if milestone is not None:
        for stem in required_archives(milestone):
            if f"{stem}.zip" not in assets:
                raise ValueError(f"M{milestone} release list lacks {stem}.zip")
            if stem.removeprefix("skia-build-") not in ADDITIONAL_TARGETS:
                raise ValueError(f"No download row for {stem}.zip")
    project = f"{server}/{repo}"
    base = f"{project}/releases/download/{quote(tag)}"

    def link(name, label):
        return f"[{label}]({base}/{quote(name, safe='')})"

    def download_rows(targets):
        rows = []
        for target, (platform, description) in targets.items():
            name = f"skia-build-{target}.zip"
            if name in assets:
                rows.append(f"| {platform} | {description} | {link(name, 'Download ZIP')} |")
        return rows

    header = ["| Platform | Build target | Download |", "| --- | --- | --- |"]
    lines = [
        "## Download for your build",
        "",
        "Pick the ZIP for the platform and architecture your app targets."
        " It includes headers and prebuilt static libraries, including Dawn where enabled."
        " For a typical build, one ZIP is enough.",
        "",
        *header,
        *download_rows(TARGETS),
    ]
    additional = download_rows(ADDITIONAL_TARGETS)
    framework = "Skia.xcframework.zip"
    if framework in assets:
        additional.insert(
            0,
            "| Apple XCFramework | One bundle of headers and static libraries for Xcode projects"
            " that link an XCFramework. Includes macOS, iPhone and Apple Vision Pro builds,"
            " with device and simulator versions for iOS and visionOS. | "
            f"{link(framework, 'Download XCFramework')} |",
        )
    if additional:
        lines += [
            "", "## Additional downloads", "",
            "| Package | When to use it | Download |", header[1], *additional,
        ]

    lines += [
        "",
        f"See the [consumer example]({project}/tree/{revision}/example)"
        f" and [build and toolchain notes]({project}/blob/{revision}/README.md).",
    ]
    rows = []
    recorded = {f"skia-build-{target}": f"{platform} · {description}"
                for target, (platform, description) in (TARGETS | ADDITIONAL_TARGETS).items()}
    recorded["Skia.xcframework"] = "Apple XCFramework"
    for stem, label in recorded.items():
        if f"{stem}.zip" not in assets:
            continue
        records = [
            link(name, record)
            for kind, record in (
                (r"legal-manifest", "License inventory"),
                (r"[^.]+-toolchain", "Toolchain receipt"),
                (r"provenance-attestation", "Build attestation"),
            )
            for name in sorted(assets)
            if re.fullmatch(rf"{re.escape(stem)}\.{kind}\.sha256-[0-9a-f]{{64}}\.(?:sigstore\.)?json", name)
        ]
        if records:
            rows.append(f"| {label} | {' · '.join(records)} |")

    lines += ["", "## Build records", ""]
    lock = "skia-release-lock.json"
    if lock in assets:
        lines += [f"The {link(lock, 'release lock')} records the exact Skia and Dawn source revisions.", ""]
    if rows:
        lines += [
            "The license inventory lists the source and licenses for the linked code."
            " The toolchain receipt records the compiler and SDK used to build it."
            " The attestation lets you verify which workflow produced the files."
            " For building your app, start with the ZIP above.",
            "",
            "<details>",
            "<summary>Records by build target</summary>",
            "",
            "| Build target | Records |",
            "| --- | --- |",
            *rows,
            "",
            "</details>",
        ]
    return "\n".join(lines).rstrip() + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--milestone", type=int, required=True)
    parser.add_argument("server")
    parser.add_argument("repo")
    parser.add_argument("tag")
    parser.add_argument("revision")
    parser.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        print(render(args.server, args.repo, args.tag, args.revision, args.files,
                     milestone=args.milestone), end="")
    except ValueError as error:
        parser.error(str(error))
