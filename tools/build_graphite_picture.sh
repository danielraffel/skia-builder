#!/usr/bin/env bash
# Links the picture page against an unpacked graphite-webgpu release archive.
# Needs em++ from the archive's Emscripten version on PATH.
set -euo pipefail
[ $# -eq 2 ] || [ $# -eq 3 ] || { echo "usage: $0 <unpacked-archive> <out-dir> [graphite-webgpu|graphite-webgpu-simd]" >&2; exit 2; }
repo="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$2"
# The port file only exists inside the Skia patch; recover it from there.
awk '/^\+\+\+ b\/third_party\/dawn\/skia_emdawnwebgpu.py/{f=1;next} /^--- /{f=0} f&&/^\+/{print substr($0,2)}' \
  "$repo/patches/dawn_graphite_webgpu_emscripten.patch" > "$2/skia_emdawnwebgpu.py"
variant="${3:-graphite-webgpu}"
flags=(-std=c++20)
case "$variant" in
  graphite-webgpu) ;;
  graphite-webgpu-simd) flags+=(-msimd128) ;;
  *) echo "unknown Graphite variant" >&2; exit 2 ;;
esac
libs=()
while IFS= read -r lib; do libs+=("$lib"); done < <(find "$1/build/wasm-$variant" -name '*.a')
python3 "$repo/tools/make_picture_assets.py" "$2/picture_assets.h"
# NDEBUG matches the release library; the default 64 KB stack is small for SkSL.
em++ "${flags[@]}" -O2 -DNDEBUG -fexceptions -sSUPPORT_LONGJMP=emscripten -fno-rtti -I"$1/build/include" -I"$2" \
  -DSK_TRIVIAL_ABI='[[clang::trivial_abi]]' \
  "$repo/example/main-wasm-graphite-picture.cpp" "${libs[@]}" \
  --use-port="$2/skia_emdawnwebgpu.py" -sERROR_ON_UNDEFINED_SYMBOLS=1 \
  -sSTACK_SIZE=1MB -sALLOW_MEMORY_GROWTH=1 -o "$2/graphite-picture.js"
cp "$repo/example/graphite-picture.html" "$2/"
