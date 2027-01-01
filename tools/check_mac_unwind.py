#!/usr/bin/env python3
"""Link each shipped Mac library separately so one cannot mask the other."""
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import zipfile

from archive_cell import cell_for_archive

SOURCE = Path(__file__).with_name("mac_unwind.cpp").resolve()
PREFIX = "__ZNSt3__112basic_stringIcNS_11char_traitsIcEENS_9allocatorIcEEE"
HELPERS = ("25__init_copy_ctor_externalEPKcm", "17__assign_externalEPKc",
           "17__assign_externalEPKcm", "17__assign_no_aliasILb0EEERS5_PKcm",
           "17__assign_no_aliasILb1EEERS5_PKcm")


def encodings(link_map, dump, library):
    objects = dict(re.findall(r"^\[\s*(\d+)\] (.+)$", link_map, re.M))
    symbols = {name: (int(addr, 16), obj) for addr, obj, name in re.findall(
        r"^(0x\w+)\s+0x\w+\s+\[\s*(\d+)\]\s+(\S+)", link_map, re.M)}
    base = symbols["__mh_execute_header"][0]
    # Adjacent functions with the same encoding may share a range. The final
    # top-level index is a sentinel, never extend the last range past it.
    end = int(re.findall(r"function offset=(0x\w+), 2nd level page offset=0x0+,", dump)[-1], 16)
    entries = [(int(off, 16), int(code, 16)) for off, code in re.findall(
        r"function offset=(0x\w+), encoding(?:\[\d+\])?=(0x\w+)", dump)]
    result = {}
    for helper in HELPERS:
        address, obj = symbols[PREFIX + helper]
        if not objects[obj].startswith(library + "("):
            raise ValueError(f"{helper} did not come from {library}: {objects[obj]}")
        offset = address - base
        if not entries or not entries[0][0] <= offset < end:
            raise ValueError(f"missing unwind range for {helper}")
        result[helper] = next(code for start, code in reversed(entries) if start <= offset)
    return result


def probe(root, arch, library, *, negative=False):
    flags = [f"-Wl,-u,{PREFIX}{name}" for name in HELPERS]
    subprocess.run(["xcrun", "clang++", "-arch", arch, "-std=c++20", "-O2", SOURCE,
                    library, "-Wl,-dead_strip,-map,link.map", *flags, "-o", "probe"],
                   cwd=root, check=True)
    dump = subprocess.check_output(["xcrun", "llvm-objdump", "--unwind-info", "probe"],
                                   cwd=root, text=True)
    codes = encodings((root / "link.map").read_text(), dump, library)
    print(arch, library, "archive bytes", (root / library).stat().st_size,
          "linked bytes", (root / "probe").stat().st_size,
          {key: f"{code:08x}" for key, code in codes.items()}, flush=True)
    bad = [name for name, code in codes.items() if not code & 0x0f000000]
    if negative:
        if HELPERS[0] not in bad:
            raise ValueError("negative control unexpectedly has copy unwind data")
    elif bad:
        raise ValueError(f"{library}: no unwind data for {bad}")
    if arch == platform.machine() and (not negative or arch == "arm64"):
        rc = subprocess.run([root / "probe"], timeout=10).returncode
        print(arch, library, "runtime exit", rc, flush=True)
        if rc != (86 if negative else 0):
            raise ValueError("unexpected exception propagation result")


def check(path):
    cell = cell_for_archive(path.name)
    if cell["platform"] != "mac" or cell["variant"] != "gpu":
        raise ValueError("expected a Mac GPU archive")
    with tempfile.TemporaryDirectory() as temp, zipfile.ZipFile(path) as z:
        root = Path(temp)
        for arch in cell["architectures"]:
            for negative in (True, False):
                flags = (["-fno-unwind-tables", "-fno-asynchronous-unwind-tables"]
                         if negative else ["-funwind-tables"])
                subprocess.run(["xcrun", "clang++", "-arch", arch, "-std=c++20", "-O2",
                                "-DCONTROL", "-fno-exceptions", *flags, "-c", SOURCE,
                                "-o", "control.o"], cwd=root, check=True)
                subprocess.run(["xcrun", "ar", "rcs", "control.a", "control.o"], cwd=root, check=True)
                probe(root, arch, "control.a", negative=negative)
            folder = "build/mac-gpu/lib/" + cell["configuration"] + "/"
            if len(cell["architectures"]) == 1:
                folder += arch + "/"
            for library in ("libskia.a", "libdawn_combined.a"):
                if z.namelist().count(folder + library) != 1:
                    raise ValueError(f"missing or ambiguous {folder}{library}")
                (root / library).write_bytes(z.read(folder + library))
                probe(root, arch, library)


if __name__ == "__main__":
    check(Path(sys.argv[1]))
