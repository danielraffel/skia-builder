#!/usr/bin/env python3
"""Verify the symbols and provenance of a Graphite WebGPU wasm archive."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import stat
import subprocess
import tempfile
import zipfile
from pathlib import Path

FORBIDDEN = (
    # Shared SkImage and SkMesh APIs retain GrDirectContext* parameters in CPU builds.
    ("GrDirectContext", re.compile(
        r"\b(?:GrDirectContext::|(?:vtable|typeinfo(?: name)?) for GrDirectContext\b)"
    )),
    ("GrGL", re.compile(r"\bGrGL[A-Za-z0-9_]*", re.IGNORECASE)),
    ("ganesh", re.compile(r"\bganesh\b", re.IGNORECASE)),
    ("GLES", re.compile(r"\bGLES[A-Za-z0-9_]*", re.IGNORECASE)),
    ("WebGL", re.compile(r"\bWebGL[A-Za-z0-9_]*", re.IGNORECASE)),
)
REQUIRED = {
    "graphite": re.compile(r"\bskgpu::graphite::"),
    "Dawn": re.compile(r"\bskgpu::graphite::ContextFactory::MakeDawn\("),
    "webgpu": re.compile(r"^\s+U wgpu[A-Z][A-Za-z0-9_]+$", re.MULTILINE),
}
METADATA_PATH = "build/wasm-graphite-webgpu/metadata.json"
# In the order the build applies them (GRAPHITE_WASM_PATCHES in build-skia.py).
PATCHES = ("dawn_graphite_webgpu_emscripten.patch", "graphite_wasm_storage_and_immediates.patch")
# Every library the archive promises (LIBS["wasm"] in build-skia.py) and symbols
# each must define itself: several also carry copies of other libraries' objects.
LIBRARY_DIR = "build/wasm-graphite-webgpu/lib/Release/"
PROMISED = {
    "libskia.a": ("SkCanvas::drawPath(", "XML_ParserCreate", "BrotliDecoderDecompress"),
    "libskparagraph.a": ("skia::textlayout::ParagraphBuilder::make(",),
    "libskshaper.a": ("SkShapers::HB::ShapeThenWrap(", "hb_shape"),
    "libskunicode_core.a": ("SkUnicode::convertUtf8ToUtf16(",),
    # The second is the Unicode data, so no separate icudtl.dat is packaged.
    "libskunicode_icu.a": ("SkUnicodes::ICU::Make()", "icudt#_dat"),
    "libsvg.a": ("SkSVGDOM::Builder::make(",),
    "libskottie.a": ("skottie::Animation::Builder::make(",),
    "libsksg.a": ("sksg::RenderNode::render(",),
    "libskresources.a": ("skresources::DataURIResourceProviderProxy::Make(",),
    "libjsonreader.a": ("skjson::DOM::DOM(",),
}
HEADER_DIR = "build/include/"
HEADERS = (
    "include/core/SkCanvas.h",
    "modules/skparagraph/include/ParagraphBuilder.h",
    "modules/skshaper/include/SkShaper.h",
    "modules/skunicode/include/SkUnicode_icu.h",
    "modules/svg/include/SkSVGDOM.h",
    "modules/skottie/include/Skottie.h",
    "modules/sksg/include/SkSGRenderNode.h",
    "modules/skresources/include/SkResources.h",
    "modules/jsonreader/SkJSONReader.h",
)


def symbols(archive: Path) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with zipfile.ZipFile(archive) as bundle:
            root = root.resolve()
            for info in bundle.infolist():
                target = (root / info.filename).resolve()
                if target != root and root not in target.parents:
                    raise ValueError(f"archive member escapes extraction root: {info.filename}")
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    raise ValueError(f"archive member is a symlink: {info.filename}")
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(info) as source, target.open("wb") as destination:
                    destination.write(source.read())
        libraries = sorted(root.rglob("*.a"))
        if not libraries:
            raise ValueError("archive contains no static libraries")
        output = []
        for library in libraries:
            result = subprocess.run(["llvm-nm", "-C", str(library)], capture_output=True, text=True)
            if result.returncode:
                raise ValueError(f"llvm-nm failed for {library.name}: {result.stderr.strip()}")
            output.append(f"library {library.relative_to(root).as_posix()}\n{result.stdout}")
        return "\n".join(output)


def undefined_promises(text: str) -> list[str]:
    """Promised symbols that their own library does not define, from ``symbols``."""
    parts = re.split(r"(?m)^library (\S+)$", text)
    listings = dict(zip(parts[1::2], parts[2::2]))
    missing = []
    for library, names in PROMISED.items():
        for name in names:
            pattern = re.escape(name).replace(r"\#", r"\d+")
            end = "" if name.endswith("(") else "(?!\\S)"
            if not re.search(rf"(?m)^[0-9a-f]+ [TD] {pattern}{end}", listings.get(LIBRARY_DIR + library, "")):
                missing.append(f"{library} does not define {name}")
    return missing


def verify(archive: Path, metadata: Path) -> list[str]:
    problems = []
    data = json.loads(metadata.read_text(encoding="utf-8"))
    if data.get("backend") != "graphite-webgpu" or data.get("patched") is not True:
        problems.append("metadata does not describe a patched Graphite WebGPU slice")
    args = data.get("gn_args", {})
    for key, expected in (("skia_enable_graphite", True), ("skia_enable_ganesh", False),
                          ("skia_use_webgpu", True), ("skia_use_webgl", False), ("skia_use_gl", False)):
        if args.get(key) != expected:
            problems.append(f"metadata gn_args {key} must be {expected!r}")
    patch_entries = data.get("patches", [])
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
        metadata_entries = [name for name in names if name == METADATA_PATH]
        if len(metadata_entries) != 1:
            problems.append(f"archive must contain exactly one packaged metadata file at {METADATA_PATH}")
        else:
            try:
                packaged = json.loads(bundle.read(METADATA_PATH))
            except (json.JSONDecodeError, UnicodeDecodeError) as error:
                problems.append(f"packaged metadata is not valid JSON: {error}")
            else:
                if packaged != data:
                    problems.append("packaged metadata does not match the supplied metadata")
        if [entry.get("file") for entry in patch_entries] != list(PATCHES):
            problems.append("metadata must name exactly these Skia patches, in order: " + ", ".join(PATCHES))
        for path in (*(LIBRARY_DIR + name for name in PROMISED), *(HEADER_DIR + name for name in HEADERS)):
            if path not in names:
                problems.append(f"archive does not contain {path}")
        for entry in patch_entries:
            patch_name = entry.get("file")
            expected_digest = entry.get("sha256")
            candidates = [name for name in names
                          if name.endswith("/" + str(patch_name)) or name == patch_name]
            if len(candidates) != 1:
                problems.append(f"archive does not contain the metadata patch {patch_name}")
            else:
                actual = hashlib.sha256(bundle.read(candidates[0])).hexdigest()
                if actual != expected_digest:
                    problems.append(f"archive patch digest does not match metadata: {patch_name}")
    text = symbols(archive)
    missing = [name for name, pattern in REQUIRED.items() if not pattern.search(text)]
    if missing:
        problems.append("missing required symbols: " + ", ".join(missing))
    problems += undefined_promises(text)
    found = [name for name, pattern in FORBIDDEN if pattern.search(text)]
    if found:
        problems.append("forbidden Ganesh/GL symbols: " + ", ".join(found))
    return problems


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("metadata", type=Path)
    args = parser.parse_args()
    problems = verify(args.archive, args.metadata)
    for problem in problems:
        print(f"verify-wasm-graphite: {problem}")
    return bool(problems)


if __name__ == "__main__":
    raise SystemExit(main())
