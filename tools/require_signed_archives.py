#!/usr/bin/env python3
"""Refuse to publish a release that holds an unsigned archive.

Given the downloaded artifacts of a build-skia.yml run, every
``skia-build-*/skia-build-*.zip`` must have exactly one attestation bundle that
covers it and the provenance records beside it. So must the XCFramework, which
every full release publishes and which has no records.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_attestation_bundle import problems_for  # noqa: E402


XCFRAMEWORK = "Skia.xcframework/Skia.xcframework.zip"


def problems(root: Path) -> list[str]:
    archives = sorted(root.glob("skia-build-*/skia-build-*.zip"))
    if not archives:
        return [f"no archives under {root}"]
    found = []
    if (root / XCFRAMEWORK).is_file():
        archives.append(root / XCFRAMEWORK)
    else:
        found.append(f"{XCFRAMEWORK} is missing")
    for archive in archives:
        bundles = sorted(root.glob(
            f"skia-build-*-attestation/{archive.stem}.provenance-attestation.sha256-*.sigstore.json"))
        if len(bundles) != 1:
            found.append(f"{archive.name}: expected one attestation bundle, found {len(bundles)}")
            continue
        found += problems_for(bundles[0], archive, sorted((archive.parent / "provenance-assets").glob("*.json")))
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", type=Path, required=True)
    found = problems(parser.parse_args(argv).artifacts)
    for problem in found:
        print(f"require-signed-archives: {problem}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
