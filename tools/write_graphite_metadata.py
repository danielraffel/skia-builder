#!/usr/bin/env python3
"""Write provenance metadata for the Graphite WebGPU wasm slice."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--skia-commit", required=True)
    parser.add_argument("--dawn-commit", required=True)
    parser.add_argument("--milestone", type=int, required=True)
    parser.add_argument("--emsdk-version", default="6.0.2")
    parser.add_argument("--patch", type=Path, required=True)
    parser.add_argument("--gn-args-file", type=Path, required=True)
    args = parser.parse_args()
    patch = args.patch.resolve()
    payload = {
        "schema": 1,
        "skia": {"commit": args.skia_commit, "milestone": args.milestone},
        "dawn": {"commit": args.dawn_commit, "binding": "emdawnwebgpu"},
        "emscripten": args.emsdk_version,
        "target": "wasm32",
        "backend": "graphite-webgpu",
        "patched": True,
        "patches": [{"file": patch.name, "sha256": digest(patch)}],
        "gn_args": {
            "skia_enable_graphite": True,
            "skia_enable_ganesh": False,
            "skia_use_dawn": True,
            "skia_use_webgpu": True,
            "skia_use_webgl": False,
            "skia_use_gl": False,
            "skia_use_vulkan": False,
            "target_os": "wasm",
            "target_cpu": "wasm",
            "effective_text": args.gn_args_file.read_text(encoding="utf-8"),
        },
        "compile_flags": ["-fno-exceptions", "-fno-rtti"],
        "defines": ["__EMSCRIPTEN__"],
        "asyncify": False,
        "jspi": False,
        "pthreads": False,
    }
    args.output.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
