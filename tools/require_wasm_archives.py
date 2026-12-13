#!/usr/bin/env python3
"""Refuse to attest or publish a milestone without its required Wasm archives.

Skia M160 and later publish a scalar and a SIMD WebAssembly archive.  Older
milestones publish only the scalar one.  A missing ZIP, a missing attestation
bundle, or a bundle that does not attest the ZIP's sha256 fails the run.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_attestation_bundle import problems_for  # noqa: E402

SCALAR = "skia-build-wasm-wasm32-gpu-release"
SIMD = "skia-build-wasm-wasm32-gpu-simd-release"
SIMD_MIN_MILESTONE = 160


def required_archives(milestone: int) -> list[str]:
    return [SCALAR] + ([SIMD] if milestone >= SIMD_MIN_MILESTONE else [])


def problems(milestone: int, root: Path, attestation: Path | None) -> list[str]:
    found = []
    for name in required_archives(milestone):
        archive = root / name / f"{name}.zip"
        if not archive.is_file():
            found.append(f"M{milestone} requires {name}.zip; {archive} is missing")
            continue
        if attestation is None:
            continue
        bundles = sorted(attestation.glob(f"{name}.provenance-attestation.sha256-*.sigstore.json"))
        if len(bundles) != 1:
            found.append(f"{name}: expected one attestation bundle in {attestation}, found {len(bundles)}")
            continue
        found += problems_for(bundles[0], archive, [])
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--milestone", type=int, required=True)
    parser.add_argument("--archives", type=Path, required=True, help="directory holding <name>/<name>.zip")
    parser.add_argument("--attestation", type=Path, help="directory of per-cell bundles to verify")
    args = parser.parse_args(argv)
    found = problems(args.milestone, args.archives, args.attestation)
    for problem in found:
        print(f"require-wasm-archives: {problem}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
