#!/usr/bin/env python3
"""Link and run a Skottie consumer against a packaged Wasm archive.

The archive is extracted, every ``lib*.a`` it ships is linked into a consumer
with the pinned Emscripten and ``-sERROR_ON_UNDEFINED_SYMBOLS=1``, and the
result runs under Node.  Every object member is also disassembled: the SIMD
archive must contain real SIMD instructions (a ``+simd128`` feature tag alone
proves nothing), and the scalar archive must contain neither the tag nor an
instruction.

Browser programs may use WebAssembly exceptions, so the check also refuses
archives that call longjmp through JavaScript, and decodes a corrupt PNG in a
program built with ``-fwasm-exceptions``: libpng reports errors with longjmp.

    check_wasm_package.py --emcc <emcc> --archive <name>.zip --variant simd|scalar
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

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

EXCEPTIONS_CONSUMER = r'''
#include "include/codec/SkCodec.h"
#include "include/codec/SkPngDecoder.h"
#include "include/core/SkBitmap.h"
#include "include/core/SkData.h"
#include "include/core/SkStream.h"
#include "include/encode/SkPngEncoder.h"
#include <cstdint>
#include <cstdio>
#include <stdexcept>
#include <string>
static int decode(const std::string& png) {
    SkCodec::Result opened;
    auto codec = SkPngDecoder::Decode(SkData::MakeWithCopy(png.data(), png.size()), &opened);
    if (!codec) return -1;
    SkBitmap out;
    out.allocPixels(codec->getInfo());
    return codec->getPixels(out.info(), out.getPixels(), out.rowBytes());
}
int main() {
    bool caught = false;
    try { throw std::runtime_error("x"); } catch (const std::exception&) { caught = true; }
    if (!caught) { std::puts("exceptions: not caught"); return 1; }
    SkBitmap image;
    image.allocN32Pixels(64, 64);
    for (int y = 0; y < 64; ++y)
        for (int x = 0; x < 64; ++x)
            *image.getAddr32(x, y) = 0xFF000000u | (uint32_t(x * y) * 2654435761u >> 8);
    SkDynamicMemoryWStream stream;
    if (!SkPngEncoder::Encode(&stream, image.pixmap(), {})) { std::puts("png: encode failed"); return 1; }
    auto data = stream.detachAsData();
    std::string png(static_cast<const char*>(data->data()), data->size());
    if (decode(png) != SkCodec::kSuccess) { std::puts("png: intact image refused"); return 1; }
    png.replace(png.size() / 3, 200, 200, char(0x5a));
    int corrupt = decode(png);
    if (corrupt != SkCodec::kErrorInInput && corrupt != SkCodec::kIncompleteInput) {
        std::printf("png: corrupt image gave result %d\n", corrupt);
        return 1;
    }
    std::puts("png: ok");
    return 0;
}
'''


def leb128(data: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    for _ in range(10):
        if pos >= len(data):
            raise ValueError("truncated LEB128 value")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
    raise ValueError("LEB128 value is too large")


def target_features(wasm: bytes) -> set[str]:
    """``+name`` entries of the ``target_features`` custom section, if any."""
    if wasm[:4] != b"\0asm":
        raise ValueError("not a WebAssembly binary")
    pos = 8
    features = set()
    while pos < len(wasm):
        section, pos = wasm[pos], pos + 1
        size, pos = leb128(wasm, pos)
        end = pos + size
        if end > len(wasm):
            raise ValueError("truncated WebAssembly section")
        if section == 0:
            length, body = leb128(wasm, pos)
            if body + length > end:
                raise ValueError("truncated WebAssembly custom section name")
            if wasm[body:body + length] == b"target_features":
                body += length
                count, body = leb128(wasm, body)
                for _ in range(count):
                    if body >= end:
                        raise ValueError("truncated WebAssembly target feature")
                    prefix, body = wasm[body], body + 1
                    length, body = leb128(wasm, body)
                    if body + length > end:
                        raise ValueError("truncated WebAssembly target feature name")
                    if prefix not in (ord("+"), ord("-")):
                        raise ValueError("invalid WebAssembly target feature prefix")
                    if chr(prefix) == "+":
                        features.add(wasm[body:body + length].decode())
                    body += length
                if body != end:
                    raise ValueError("trailing WebAssembly target feature data")
                pos = end
                continue
        pos = end
    return features


# Mirrors LIBS["wasm"] in build-skia.py; move_libs only warns about a missing one.
EXPECTED_LIBS = ("libskia.a", "libskottie.a", "libjsonreader.a", "libskresources.a", "libskshaper.a",
                 "libsksg.a", "libskparagraph.a", "libsvg.a", "libskunicode_core.a")
# Skia's Wasm GPU build calls GL; CanvasKit links the same way.
WHOLE_ARCHIVE_FLAGS = ("-lGL", "-sMAX_WEBGL_VERSION=2")
UNICODE_BACKENDS = ("libskunicode_icu.a", "libskunicode_libgrapheme.a")
MAX_PACKAGE_ENTRIES = 8_192
MAX_PACKAGE_COMPRESSED_BYTES = 128 * 1024 * 1024
MAX_PACKAGE_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
MAX_PACKAGE_MEMBER_BYTES = 64 * 1024 * 1024
MAX_AR_BYTES = 256 * 1024 * 1024
MAX_AR_MEMBERS = 100_000


def resolve_objdump(emcc: str) -> str:
    """Find the llvm-objdump shipped with or available beside Emscripten."""
    try:
        result = subprocess.run([emcc, "-print-prog-name=llvm-objdump"], capture_output=True,
                                text=True, check=False)
    except OSError:
        result = None
    if result is not None:
        printed = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if printed:
            candidate = printed[-1]
            if Path(candidate).is_file() and os.access(candidate, os.X_OK):
                return candidate
            found = shutil.which(candidate)
            if found:
                return found
    candidates = []
    emsdk = os.environ.get("EMSDK")
    if emsdk:
        candidates.append(Path(emsdk) / "upstream" / "bin" / "llvm-objdump")
    candidates.append(Path(emcc).resolve().parent.parent / "bin" / "llvm-objdump")
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which("llvm-objdump")
    if found:
        return found
    raise RuntimeError(f"cannot find llvm-objdump for {emcc}")


def resolve_emxx(emcc: str) -> str:
    """Use Emscripten's C++ driver when linking C++ Skia archives."""
    candidate = Path(emcc).with_name("em++")
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    found = shutil.which("em++")
    if found:
        return found
    raise RuntimeError(f"cannot find em++ beside {emcc}")


def archive_members(path: Path):
    """``(name, bytes)`` of each object member of an ``ar`` archive."""
    try:
        if path.stat().st_size > MAX_AR_BYTES:
            raise ValueError(f"{path.name} exceeds the ar archive size limit")
        data = path.read_bytes()
    except OSError as error:
        raise ValueError(f"cannot read {path.name}: {error}") from error
    if data[:8] != b"!<arch>\n":
        raise ValueError(f"{path.name} is not an ar archive")
    pos = 8
    member_count = 0
    while pos < len(data):
        member_count += 1
        if member_count > MAX_AR_MEMBERS:
            raise ValueError(f"{path.name} exceeds the ar member limit")
        if len(data) - pos < 60:
            raise ValueError(f"{path.name} has a truncated ar header")
        header = data[pos:pos + 60]
        if header[58:60] != b"`\n":
            raise ValueError(f"{path.name} has an invalid ar header trailer")
        try:
            name = header[:16].decode("ascii").rstrip(" ")
        except UnicodeDecodeError as error:
            raise ValueError(f"{path.name} has a non-ASCII member name") from error
        def number(start: int, end: int, base: int, field: str) -> int:
            try:
                text = header[start:end].decode("ascii").strip(" ")
            except UnicodeDecodeError as error:
                raise ValueError(f"{path.name}:{name} has an invalid {field}") from error
            digits = "0123456789" if base == 10 else "01234567"
            if not text or any(char not in digits for char in text):
                raise ValueError(f"{path.name}:{name} has an invalid {field}")
            return int(text, base)

        special = name in (
            "/", "//", "/SYM64/", "__.SYMDEF", "__.SYMDEF SORTED",
            "__.SYMDEF_64", "__.SYMDEF_64 SORTED",
        )
        if not special:
            number(16, 28, 10, "timestamp")
            number(28, 34, 10, "uid")
            number(34, 40, 10, "gid")
            number(40, 48, 8, "mode")
        size = number(48, 58, 10, "member size")
        body_start = pos + 60
        body_end = body_start + size
        if body_end > len(data):
            raise ValueError(f"{path.name}:{name} has a truncated member")
        pos = body_end
        if size & 1:
            if pos >= len(data) or data[pos:pos + 1] != b"\n":
                raise ValueError(f"{path.name}:{name} has an invalid padding byte")
            pos += 1
        body = data[body_start:body_end]
        if special:
            continue  # the archive's symbol and long-name tables
        if body[:4] != b"\0asm":
            # LTO bitcode or anything else cannot be inspected for SIMD.
            raise ValueError(f"{path.name}:{name} is not a WebAssembly object; cannot inspect it")
        yield name, body


SIMD_INSTRUCTION = re.compile(r"\b(?:v128|i8x16|i16x8|i32x4|i64x2|f32x4|f64x2)\.[a-z_0-9.]+")


def simd_members(libs: list[Path], objdump: str) -> tuple[list[str], list[str]]:
    """Object members (linked or not) tagged simd128, and those with SIMD instructions."""
    tagged, executing = [], []
    with tempfile.TemporaryDirectory() as tmp:
        for lib in libs:
            for index, (name, body) in enumerate(archive_members(lib)):
                label = f"{lib.name}:{name}"
                if "simd128" in target_features(body):
                    tagged.append(label)
                member = Path(tmp) / f"{index}.o"
                member.write_bytes(body)
                result = subprocess.run([objdump, "-d", str(member)], capture_output=True, text=True)
                if result.returncode:
                    raise RuntimeError(f"cannot disassemble {label}: {result.stderr.strip()[-500:]}")
                if SIMD_INSTRUCTION.search(result.stdout):
                    executing.append(label)
                member.unlink()
    return tagged, executing


def js_longjmp_members(libs: list[Path]) -> list[str]:
    """Object members that call longjmp through JavaScript."""
    return [f"{lib.name}:{name}" for lib in libs for name, body in archive_members(lib)
            if b"emscripten_longjmp" in body]


def include_root(root: Path) -> Path:
    found = next(root.rglob("modules/skottie/include/Skottie.h"), None)
    if found is None:
        raise SystemExit("the archive ships no modules/skottie/include/Skottie.h")
    return found.parents[3]


def extract_package(archive: Path, destination: Path) -> None:
    """Extract a bounded, relative ZIP package."""
    try:
        compressed = archive.stat().st_size
    except OSError as error:
        raise ValueError(f"cannot stat {archive.name}: {error}") from error
    if compressed > MAX_PACKAGE_COMPRESSED_BYTES:
        raise ValueError(f"{archive.name} exceeds the compressed package size limit")
    with zipfile.ZipFile(archive) as bundle:
        entries = bundle.infolist()
        if len(entries) > MAX_PACKAGE_ENTRIES:
            raise ValueError(f"{archive.name} exceeds the package member limit")
        uncompressed = 0
        for entry in entries:
            if entry.file_size > MAX_PACKAGE_MEMBER_BYTES:
                raise ValueError(f"{archive.name}:{entry.filename} exceeds the member size limit")
            uncompressed += entry.file_size
            if uncompressed > MAX_PACKAGE_UNCOMPRESSED_BYTES:
                raise ValueError(f"{archive.name} exceeds the uncompressed package size limit")
            relative = PurePosixPath(entry.filename)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"{archive.name} contains an unsafe member path")
        bundle.extractall(destination)


def check(emcc: str, archive: Path, variant: str, consumer: str = CONSUMER,
          node: str = "node", include: Path | None = None,
          expected: tuple[str, ...] = EXPECTED_LIBS, backends: tuple[str, ...] = UNICODE_BACKENDS,
          whole_flags: tuple[str, ...] = WHOLE_ARCHIVE_FLAGS,
          exceptions_consumer: str = EXCEPTIONS_CONSUMER) -> list[str]:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        try:
            extract_package(archive, work / "pkg")
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            return [f"cannot extract {archive.name}: {error}"]
        libs = sorted((work / "pkg").rglob("lib*.a"))
        if not libs:
            return [f"{archive.name} ships no static libraries"]
        shipped = {lib.name for lib in libs}
        missing = [name for name in expected if name not in shipped]
        if backends and not shipped.intersection(backends):
            missing.append(" or ".join(backends))
        if missing:
            return [f"{archive.name} lacks {', '.join(missing)}"]
        try:
            js_longjmp = js_longjmp_members(libs)
        except ValueError as error:
            return [str(error)]
        if js_longjmp:
            return [f"{archive.name} has {len(js_longjmp)} member(s) that call longjmp through JavaScript, "
                    f"for example {js_longjmp[:3]}; build them with -sSUPPORT_LONGJMP=wasm"]
        (work / "consumer.cpp").write_text(consumer)
        # Skia's Wasm producer builds with is_trivial_abi; the consumer must
        # pass sk_sp by value the same way.
        emxx = resolve_emxx(emcc)
        command = [emxx, "-std=c++20", "-O1", "-sSUPPORT_LONGJMP=wasm", "-DSK_TRIVIAL_ABI=[[clang::trivial_abi]]", f"-I{include or include_root(work / 'pkg')}",
                   str(work / "consumer.cpp"), "-Wl,--start-group", *map(str, libs), "-Wl,--end-group",
                   "-sERROR_ON_UNDEFINED_SYMBOLS=1", "-sALLOW_MEMORY_GROWTH=1",
                   "-o", str(work / "consumer.js")]
        built = subprocess.run(command, capture_output=True, text=True)
        if built.returncode:
            return [f"linking the consumer against {archive.name} failed:\n{built.stderr[-4000:]}"]
        # Skia repeats some definitions across archives. Allow those while
        # force-linking every member to catch unresolved references.
        whole = subprocess.run(
            [emxx, "-std=c++20", "-O0", "-sSUPPORT_LONGJMP=wasm", "-DSK_TRIVIAL_ABI=[[clang::trivial_abi]]", str(work / "consumer.cpp"),
             f"-I{include or include_root(work / 'pkg')}", "-Wl,--whole-archive", *map(str, libs),
             "-Wl,--no-whole-archive", "-Wl,--no-gc-sections", "-sERROR_ON_UNDEFINED_SYMBOLS=1", "-sALLOW_MEMORY_GROWTH=1",
             "-Wl,--allow-multiple-definition", *whole_flags, "-o", str(work / "whole.js")], capture_output=True, text=True)
        if whole.returncode:
            return [f"force-linking every member of {archive.name} failed:\n{whole.stderr[-4000:]}"]
        ran = subprocess.run([node, str(work / "consumer.js")], capture_output=True, text=True, timeout=120)
        if ran.returncode:
            return [f"the consumer linked against {archive.name} failed to run:\n{ran.stdout}{ran.stderr}"]
        (work / "exceptions.cpp").write_text(exceptions_consumer)
        built = subprocess.run(
            [emxx, "-std=c++20", "-O1", "-fwasm-exceptions", "-DSK_TRIVIAL_ABI=[[clang::trivial_abi]]",
             f"-I{include or include_root(work / 'pkg')}", str(work / "exceptions.cpp"),
             "-Wl,--start-group", *map(str, libs), "-Wl,--end-group", "-sERROR_ON_UNDEFINED_SYMBOLS=1",
             "-sALLOW_MEMORY_GROWTH=1", "-o", str(work / "exceptions.js")], capture_output=True, text=True)
        if built.returncode:
            return [f"linking a program with WebAssembly exceptions against {archive.name} failed:\n"
                    f"{built.stderr[-4000:]}"]
        ran = subprocess.run([node, str(work / "exceptions.js")], capture_output=True, text=True, timeout=120)
        if ran.returncode:
            return [f"the program with WebAssembly exceptions linked against {archive.name} failed to run:\n"
                    f"{ran.stdout}{ran.stderr}"]
        try:
            objdump = resolve_objdump(emcc)
            tagged, executing = simd_members(libs, objdump)
        except (RuntimeError, ValueError) as error:
            return [str(error)]
        if variant == "scalar" and (tagged or executing):
            return [f"{archive.name} is the scalar archive but {len(tagged)} member(s) are tagged simd128 and "
                    f"{len(executing)} contain SIMD instructions, for example {(tagged + executing)[:3]}"]
        if variant == "simd" and not executing:
            return [f"{archive.name} is the SIMD archive but no member contains a SIMD instruction"]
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
