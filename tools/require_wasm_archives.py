#!/usr/bin/env python3
"""Refuse to publish a milestone without its required Wasm assets.

Skia M160 and later publish scalar and SIMD WebAssembly archives, and M161
adds scalar and SIMD Graphite WebGPU archives. Earlier than M160 only the
scalar WebGL archive is required. Each archive needs a legal manifest, an
emsdk receipt and an attestation covering all three files.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_attestation_bundle import problems_for, sha256_file  # noqa: E402

SCALAR = "skia-build-wasm-wasm32-gpu-release"
SIMD = "skia-build-wasm-wasm32-gpu-simd-release"
GRAPHITE = "skia-build-wasm-wasm32-graphite-webgpu-release"
GRAPHITE_SIMD = "skia-build-wasm-wasm32-graphite-webgpu-simd-release"
SIMD_MIN_MILESTONE = 160
GRAPHITE_MIN_MILESTONE = 161
RECORD_KINDS = ("legal-manifest", "emsdk-toolchain")


def required_archives(milestone: int) -> list[str]:
    required = [SCALAR]
    if milestone >= SIMD_MIN_MILESTONE:
        required.append(SIMD)
    if milestone >= GRAPHITE_MIN_MILESTONE:
        required.extend((GRAPHITE, GRAPHITE_SIMD))
    return required


def problems(milestone: int, root: Path, attestation: Path | None) -> list[str]:
    found = []
    for name in required_archives(milestone):
        archive = root / name / f"{name}.zip"
        if not archive.is_file():
            found.append(f"M{milestone} requires {name}.zip; {archive} is missing")
            continue
        if attestation is None:
            continue
        records = []
        for kind in RECORD_KINDS:
            matches = sorted((archive.parent / "provenance-assets").glob(f"{name}.{kind}.sha256-*.json"))
            if len(matches) != 1 or not matches[0].is_file():
                found.append(f"{name}: expected one {kind} file, found {len(matches)} matches")
                continue
            record = matches[0]
            if record.name != f"{name}.{kind}.sha256-{sha256_file(record)}.json":
                found.append(f"{record.name} does not carry its own sha256")
            records.append(record)
        bundles = sorted(attestation.glob(f"{name}.provenance-attestation.sha256-*.sigstore.json"))
        if len(bundles) != 1 or not bundles[0].is_file():
            found.append(f"{name}: expected one attestation bundle in {attestation}, found {len(bundles)}")
            continue
        found += problems_for(bundles[0], archive, records)
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--milestone", type=int, required=True)
    parser.add_argument("--archives", type=Path, required=True, help="directory holding <name>/<name>.zip")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--attestation", type=Path, help="directory holding bundles for the ZIPs and their records")
    mode.add_argument("--test-mode", action="store_true", help="require only the placeholder ZIPs")
    args = parser.parse_args(argv)
    found = problems(args.milestone, args.archives, args.attestation)
    for problem in found:
        print(f"require-wasm-archives: {problem}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
