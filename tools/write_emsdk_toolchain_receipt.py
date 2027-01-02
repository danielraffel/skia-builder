#!/usr/bin/env python3
"""Write a content-addressed toolchain receipt for a Wasm archive."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import zipfile
from pathlib import Path

import apple_archive
import archive_cell
from check_wasm_package import target_features
from write_apple_toolchain_receipt import Probe, canonical_bytes, toolchain_ninja_commands
from write_legal_manifest import run_tool, sha256_file
from write_linux_toolchain_receipt import compiler_program, tool_row

SCHEMA = "skia-builder.emsdk-toolchain-receipt.v1"
SDK_PATH = Path("third_party/externals/emsdk")
VERSION = r"\d+\.\d+\.\d+"
EMCC_VERSION = re.compile(r"^emcc \(.*\) (" + VERSION + r")(?:\s|$)")
CLANG_VERSION = re.compile(r"^clang version " + VERSION + r"(?:git)?(?:\s|$)")
WASM_FLAGS = re.compile(r"^-m|^--(?:sysroot|target)=|^-s[A-Z]|^-f(?:wasm|no-wasm|lto)|"
                        r"^-(?:pthread|DSKVX_DISABLE_SIMD)$")


def pinned_version(source_root: Path) -> str:
    path = source_root / "bin/activate-emsdk"
    pins = [node.value for node in ast.parse(path.read_text()).body
            if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
            and target.id == "EMSDK_VERSION" for target in node.targets)]
    if len(pins) != 1 or not isinstance(pins[0], ast.Constant):
        raise ValueError(f"{path} must declare one literal EMSDK_VERSION")
    pin = pins[0].value
    if not isinstance(pin, str) or not re.fullmatch(VERSION, pin):
        raise ValueError(f"{path} has an invalid EMSDK_VERSION")
    return pin


def compile_flags(out_dir: Path) -> list[str]:
    database = json.loads(run_tool(["ninja", "-t", "compdb", "-x", "cc", "cxx"], out_dir))
    if not database:
        raise ValueError("no Wasm compile commands")
    flags = set()
    for row in database:
        args = shlex.split(row["command"])
        # Standalone Skia sets these two defaults itself. No additional
        # visibility policy or native unwind flags belong in Wasm commands.
        visibility = [a for a in args if a.startswith(("-fvisibility", "-fno-visibility"))]
        if (any("unwind-tables" in a for a in args)
                or set(visibility) - {"-fvisibility=hidden", "-fvisibility-inlines-hidden"}
                or len(visibility) != len(set(visibility))):
            raise ValueError(f"unexpected native flags in Wasm command for {row['file']}")
        flags.update(a for a in args if WASM_FLAGS.match(a))
    return sorted(flags)


def observed_features(archive: Path) -> list[str]:
    features: set[str] = set()
    members = 0
    with zipfile.ZipFile(archive) as package:
        for name in package.namelist():
            if name.endswith(".a"):
                for member in apple_archive.parse_archive(package.read(name)).members:
                    features.update(target_features(member.data))
                    members += 1
    if not members:
        raise ValueError(f"{archive.name} has no WebAssembly object members")
    return sorted(features)


def build_receipt(archive: Path, source_root: Path, out_dir: Path) -> dict:
    target = archive_cell.cell_for_archive(archive.name)
    if target["platform"] != "wasm":
        raise ValueError(f"{archive.name} is not a Wasm build cell")
    pinned = pinned_version(source_root)
    upstream = (source_root / SDK_PATH / "upstream").resolve()
    emcc_path = upstream / "emscripten/emcc"
    commands = toolchain_ninja_commands(out_dir / "toolchain.ninja")
    for rule, executable in (("cc", "emcc"), ("cxx", "em++")):
        program = compiler_program(commands.get(rule, ""))
        if not program or (out_dir / program).resolve() != (emcc_path.parent / executable).resolve():
            raise ValueError(f"GN's {rule} rule does not use the Skia-pinned emsdk {executable}")

    probe = Probe()
    emcc = tool_row(probe, str(emcc_path), ["--version"])
    clang = tool_row(probe, str(upstream / "bin/clang"), ["--version"])
    match = EMCC_VERSION.match(emcc["version"])
    if not match or match[1] != pinned:
        raise ValueError(f"expected emsdk {pinned}, got {emcc['version']!r}")
    if not CLANG_VERSION.search(clang["version"]):
        raise ValueError(f"invalid clang version {clang['version']!r}")
    driver = probe.out([emcc["path"], "-v"], stream="both").splitlines()
    triple = "wasm32-unknown-emscripten"
    installed = Path(next((line.removeprefix("InstalledDir: ") for line in driver
                           if line.startswith("InstalledDir: ")), ""))
    if (clang["version"] not in driver or f"Target: {triple}" not in driver
            or not installed.is_absolute() or installed.resolve() != (upstream / "bin").resolve()):
        raise ValueError("emcc does not report the bundled clang as its Wasm compiler")
    for row in (emcc, clang):
        if not re.fullmatch(r"[0-9a-f]{64}", row["sha256"]):
            raise ValueError(f"could not hash {row['path']}")

    flags = compile_flags(out_dir)
    features = observed_features(archive)
    simd = target["variant"] in ("gpu-simd", "graphite-webgpu-simd")
    if ("-msimd128" in flags) != simd or ("simd128" in features) != simd:
        raise ValueError(f"{archive.name}: Ninja flags and archive features must agree on SIMD={simd}")
    return {
        "schema": SCHEMA,
        "target": target,
        "archive": {"name": archive.name, "sha256": sha256_file(archive)},
        "emsdk": {"version": pinned},
        "compiler": {"emcc": emcc, "clang": clang, "target_triple": triple,
                     "gn_toolchain_commands": commands},
        "runner_image": {"name": os.environ.get("ImageOS", "local"),
                         "version": os.environ.get("ImageVersion", "local")},
        "wasm": {"simd": simd, "compile_flags": flags},
        "observed": {"target_features": features},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--content-addressed-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        receipt = build_receipt(args.archive, args.source_root, args.out_dir)
    except (OSError, ValueError, SyntaxError, subprocess.CalledProcessError) as error:
        print(f"emsdk-toolchain: {error}", file=sys.stderr)
        return 1
    data = canonical_bytes(receipt)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(data)
    args.content_addressed_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()
    asset = args.content_addressed_dir / f"{args.archive.stem}.emsdk-toolchain.sha256-{digest}.json"
    asset.write_bytes(data)
    print(f"emsdk-toolchain: wrote {asset}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
