#!/usr/bin/env python3

import tempfile
import unittest
from pathlib import Path

import apply_windows_exceptions as patch

GN = "gn/skia/BUILD.gn"
DAWN = "third_party/dawn/cmake_utils.py"


def write_tree(root: Path) -> None:
    """The lines the script edits, as Skia has them, with neighbours it must keep."""
    for name, edits in patch.EDITS.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# before\n" + "# between\n".join(old for old, _ in edits) + "# after\n", encoding="utf-8")


class WindowsExceptionsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        write_tree(self.root)

    def read(self, name):
        return (self.root / name).read_text(encoding="utf-8")

    def test_enables_exceptions_and_type_information(self):
        self.assertTrue(patch.apply_patch(self.root))
        for name in (GN, DAWN):
            text = self.read(name)
            self.assertEqual(text.count('"/EHsc"'), 1, name)
            self.assertNotIn("_HAS_EXCEPTIONS", text)
            self.assertNotIn('"/GR-"', text)
            self.assertTrue(text.startswith("# before\n") and text.endswith("# after\n"))

    def test_a_second_run_changes_nothing(self):
        patch.apply_patch(self.root)
        first = {name: self.read(name) for name in (GN, DAWN)}
        self.assertFalse(patch.apply_patch(self.root))
        self.assertEqual({name: self.read(name) for name in (GN, DAWN)}, first)

    def test_a_changed_source_is_refused_and_left_alone(self):
        for name in (GN, DAWN):
            with self.subTest(name=name):
                write_tree(self.root)
                path = self.root / name
                path.write_text(self.read(name).replace("_HAS_EXCEPTIONS=0", "_HAS_EXCEPTIONS=0 "), encoding="utf-8")
                before = {each: self.read(each) for each in (GN, DAWN)}
                with self.assertRaises(RuntimeError):
                    patch.apply_patch(self.root)
                self.assertEqual({each: self.read(each) for each in (GN, DAWN)}, before)


if __name__ == "__main__":
    unittest.main()
