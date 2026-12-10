#!/usr/bin/env python3
"""Link and run a Skottie consumer against a packaged Wasm archive.

The archive is extracted, every ``lib*.a`` it ships is linked into a consumer
with the pinned Emscripten and ``-sERROR_ON_UNDEFINED_SYMBOLS=1``, and the
result runs under Node.  The linked binary's ``target_features`` section must
carry ``+simd128`` for the SIMD archive and must not for the scalar one.

    check_wasm_package.py --emcc <emcc> --archive <name>.zip --variant simd|scalar
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

CONSUMER = r'''
#include "modules/skottie/include/Skottie.h"
#include <cstdio>
int main() {
    static const char json[] =
        "{\"v\":\"5.7.0\",\"fr\":30,\"ip\":0,\"op\":30,\"w\":64,\"h\":64,\"nm\":\"t\","
        "\"ddd\":0,\"assets\":[],\"layers\":[{\"ddd\":0,\"ind\":1,\"ty\":1,\"nm\":\"s\","
        "\"sw\":64,\"sh\":64,\"sc\":\"#ff0000\",\"ip\":0,\"op\":30,\"st\":0,"
        "\"ks\":{\"o\":{\"a\":0,\"k\":100},\"p\":{\"a\":0,\"k\":[32,32,0]}}}]}";
    auto animation = skottie::Animation::Builder().make(json, sizeof(json) - 1);
    if (!animation) { std::puts("skottie: parse failed"); return 1; }
    std::puts("skottie: ok");
    return 0;
}
'''


def leb128(data: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def target_features(wasm: bytes) -> set[str]:
    """``+name`` entries of the ``target_features`` custom section, if any."""
    if wasm[:4] != b"\0asm":
        raise ValueError("not a WebAssembly binary")
    pos = 8
    while pos < len(wasm):
        section, pos = wasm[pos], pos + 1
        size, pos = leb128(wasm, pos)
        end = pos + size
        if section == 0:
            length, body = leb128(wasm, pos)
            if wasm[body:body + length] == b"target_features":
                body += length
                count, body = leb128(wasm, body)
                features = set()
                for _ in range(count):
                    prefix, body = wasm[body], body + 1
                    length, body = leb128(wasm, body)
                    if chr(prefix) == "+":
                        features.add(wasm[body:body + length].decode())
                    body += length
                return features
        pos = end
    return set()


def archive_members(path: Path):
    """``(name, bytes)`` of each object member of an ``ar`` archive."""
    data = path.read_bytes()
    if data[:8] != b"!<arch>\n":
        raise ValueError(f"{path.name} is not an ar archive")
    pos = 8
    while pos + 60 <= len(data):
        name = data[pos:pos + 16].decode("ascii", "replace").strip()
        size = int(data[pos + 48:pos + 58])
        body = data[pos + 60:pos + 60 + size]
        pos += 60 + size + (size & 1)
        if body[:4] == b"\0asm":
            yield name, body


def simd_members(libs: list[Path]) -> list[str]:
    """Every object member, linked or not, that requires simd128."""
    return [f"{lib.name}:{name}" for lib in libs for name, body in archive_members(lib)
            if "simd128" in target_features(body)]


def include_root(root: Path) -> Path:
    found = next(root.rglob("modules/skottie/include/Skottie.h"), None)
    if found is None:
        raise SystemExit("the archive ships no modules/skottie/include/Skottie.h")
    return found.parents[3]


def check(emcc: str, archive: Path, variant: str, consumer: str = CONSUMER,
          node: str = "node", include: Path | None = None) -> list[str]:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(work / "pkg")
        libs = sorted((work / "pkg").rglob("lib*.a"))
        if not libs:
            return [f"{archive.name} ships no static libraries"]
        (work / "consumer.cpp").write_text(consumer)
        # Skia's Wasm producer builds with is_trivial_abi; the consumer must
        # pass sk_sp by value the same way.
        command = [emcc, "-std=c++17", "-O1", "-DSK_TRIVIAL_ABI=[[clang::trivial_abi]]", f"-I{include or include_root(work / 'pkg')}",
                   str(work / "consumer.cpp"), "-Wl,--start-group", *map(str, libs), "-Wl,--end-group",
                   "-sERROR_ON_UNDEFINED_SYMBOLS=1", "-sALLOW_MEMORY_GROWTH=1",
                   "-o", str(work / "consumer.js")]
        built = subprocess.run(command, capture_output=True, text=True)
        if built.returncode:
            return [f"linking the consumer against {archive.name} failed:\n{built.stderr[-4000:]}"]
        ran = subprocess.run([node, str(work / "consumer.js")], capture_output=True, text=True, timeout=120)
        if ran.returncode:
            return [f"the consumer linked against {archive.name} failed to run:\n{ran.stdout}{ran.stderr}"]
        simd = simd_members(libs)
        if variant == "scalar" and simd:
            return [f"{archive.name} is the scalar archive but {len(simd)} member(s) use simd128, "
                    f"for example {simd[:3]}"]
        if variant == "simd" and not simd:
            return [f"{archive.name} is the SIMD archive but no member uses simd128"]
        features = target_features((work / "consumer.wasm").read_bytes())
        if variant == "simd" and "simd128" not in features:
            return [f"{archive.name} is the SIMD archive but its binary lacks simd128 (has {sorted(features)})"]
        if variant == "scalar" and "simd128" in features:
            return [f"{archive.name} is the scalar archive but its binary uses simd128"]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--emcc", required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--variant", choices=["scalar", "simd"], required=True)
    args = parser.parse_args(argv)
    problems = check(args.emcc, args.archive, args.variant)
    for problem in problems:
        print(f"check-wasm-package: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
