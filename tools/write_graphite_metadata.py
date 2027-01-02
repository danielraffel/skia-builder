#!/usr/bin/env python3
"""Write provenance metadata for the Graphite WebGPU wasm slice."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path


EXPECTED_GN_ARGS = {
    "skia_enable_graphite": True,
    "skia_enable_ganesh": False,
    "skia_use_dawn": True,
    "skia_use_webgpu": True,
    "skia_use_webgl": False,
    "skia_use_gl": False,
    "skia_use_vulkan": False,
    "skia_enable_skparagraph": True,
    "skia_enable_skottie": True,
    "skia_enable_svg": True,
    "skia_use_expat": True,
    "skia_use_freetype_woff2": True,
    "skia_use_harfbuzz": True,
    "skia_use_icu": True,
    "target_os": "wasm",
    "target_cpu": "wasm",
}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_gn_args(text: str) -> dict[str, object]:
    """Parse scalar GN assignments from the effective build summary."""
    values: dict[str, object] = {}
    for line in text.splitlines():
        match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(true|false|\"[^\"]*\")\s*$", line)
        if not match:
            continue
        key, value = match.groups()
        values[key] = value == "true" if value in ("true", "false") else value[1:-1]
    return values


def effective_graphite_args(text: str) -> dict[str, object]:
    values = parse_gn_args(text)
    mismatches = [
        f"{key}={values.get(key)!r}, expected {expected!r}"
        for key, expected in EXPECTED_GN_ARGS.items()
        if values.get(key) != expected
    ]
    if mismatches:
        raise ValueError("GN summary is not a complete Graphite WebGPU configuration: "
                         + "; ".join(mismatches))
    return {key: values[key] for key in EXPECTED_GN_ARGS}


def graphite_compile_flags(text: str) -> list[str]:
    """Check the C codec jump mode and the additional C++ flags before recording them."""
    result = []
    for key, expected in (("extra_cflags", ["-sSUPPORT_LONGJMP=emscripten"]),
                          ("extra_cflags_cc", ["-fexceptions", "-fno-rtti"])):
        assignments = re.findall(rf"(?m)^[ \t]*{key}[ \t]*=[ \t]*(.*)$", text)
        if len(assignments) != 1 or json.loads(assignments[0]) != expected:
            raise ValueError(f"Graphite WebGPU requires {key} = {expected}")
        result.extend(expected)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--skia-commit", required=True)
    parser.add_argument("--dawn-commit", required=True)
    parser.add_argument("--milestone", type=int, required=True)
    parser.add_argument("--emsdk-version", default="6.0.2")
    parser.add_argument("--patch", type=Path, required=True, action="append",
                        help="repeat for each patch, in the order they were applied")
    parser.add_argument("--variant", default="graphite-webgpu",
                        choices=("graphite-webgpu", "graphite-webgpu-simd"))
    parser.add_argument("--gn-args-file", type=Path, required=True)
    args = parser.parse_args()
    effective_args_text = args.gn_args_file.read_text(encoding="utf-8")
    try:
        effective_args = effective_graphite_args(effective_args_text)
        compile_flags = graphite_compile_flags(effective_args_text)
    except ValueError as error:
        parser.error(str(error))
    values = parse_gn_args(effective_args_text)
    simd = args.variant == "graphite-webgpu-simd"
    if values.get("variant", "graphite-webgpu") != args.variant or values.get("skia_wasm_simd", False) is not simd:
        parser.error("GN summary does not match the requested Graphite variant")
    payload = {
        "schema": 1,
        "skia": {"commit": args.skia_commit, "milestone": args.milestone},
        "dawn": {"commit": args.dawn_commit, "binding": "emdawnwebgpu"},
        "emscripten": args.emsdk_version,
        "target": "wasm32",
        "backend": "graphite-webgpu",
        "patched": True,
        "patches": [{"file": patch.name, "sha256": digest(patch)} for patch in args.patch],
        "gn_args": {**effective_args, "effective_text": effective_args_text},
        "compile_flags": compile_flags,
        "defines": ["__EMSCRIPTEN__"],
        "asyncify": False,
        "jspi": False,
        "pthreads": False,
    }
    if simd:
        payload["variant"] = args.variant
        payload["gn_args"]["skia_wasm_simd"] = True
        payload["compile_flags"].append("-msimd128")
    args.output.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
