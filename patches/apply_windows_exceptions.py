#!/usr/bin/env python3
"""Build Skia and Dawn for Windows with C++ exceptions and type information.

Skia defines _HAS_EXCEPTIONS=0 on Windows, for itself and for Dawn's CMake
build. MSVC's standard library then compiles its exception classes differently
under the same symbol names, and a program that links the archives can end up
with those copies. Their std::runtime_error keeps the caller's string pointer,
so a handler can read freed memory.
"""

import sys
from pathlib import Path

EDITS = {
    "gn/skia/BUILD.gn": (
        ('''    cflags_cc += [ "/std:c++20" ]
''', '''    cflags_cc += [
      "/std:c++20",
      "/EHsc",  # The archives share MSVC's exception classes with their users.
    ]
'''),
        ('''      "_HAS_EXCEPTIONS=0",  # Disables exceptions in MSVC STL.
''', ""),
        ('''    if (is_win) {
      cflags_cc = [ "/GR-" ]
    } else {
''', '''    if (!is_win) {
'''),
    ),
    "third_party/dawn/cmake_utils.py": (
        ('''  # Skia builds with exceptions and RTTI disabled so we must also build Dawn that way.
  win_cxx += [
      "-D_HAS_EXCEPTIONS=0",
      "/GR-",
''', '''  # Match the exception and type information settings in gn/skia/BUILD.gn.
  win_cxx += [
      "/EHsc",
'''),
    ),
}


def apply_patch(skia_dir: Path) -> bool:
    """Apply every edit, or raise without writing anything."""
    patched = {}
    for name, edits in EDITS.items():
        path = skia_dir / name
        content = path.read_text(encoding="utf-8")
        for old, new in edits:
            if content.count(old) == 1:
                content = content.replace(old, new)
                patched[path] = content
            elif old in content or (new and new not in content):
                raise RuntimeError(f"{name}: expected one match for {old.strip().splitlines()[0]!r}")
        for setting in ("_HAS_EXCEPTIONS=0", '"/GR-"'):
            if setting in content:
                raise RuntimeError(f"{name}: still sets {setting}")
    for path, content in patched.items():
        path.write_text(content, encoding="utf-8")
    return bool(patched)


if __name__ == "__main__":
    print("  Enabled exceptions in the Windows build" if apply_patch(Path(sys.argv[1]))
          else "  Exceptions already enabled in the Windows build")
