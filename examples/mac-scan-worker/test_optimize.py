import tempfile
import unittest
from pathlib import Path

import pymupdf

from optimize import assemble, selection


class PageTest(unittest.TestCase):
    def test_ranges(self):
        self.assertEqual(selection("3-5,2,4", 8), [2, 3, 4, 5])
        for spec in ("", "0", "3-2", "1-9"):
            with self.assertRaises(ValueError):
                selection(spec, 8)

    def test_replace(self):
        with tempfile.TemporaryDirectory() as directory:
            base, patch, dest = [Path(directory) / (name + ".pdf") for name in ("base", "patch", "dest")]
            for file, text in [(base, "abcd"), (patch, "XY")]:
                with pymupdf.open() as doc:
                    for letter in text:
                        doc.new_page().insert_text((60, 60), letter)
                    doc.save(file)
            with self.assertRaises(ValueError):
                assemble(base, patch, [1], 4, dest)
            assemble(base, patch, [2, 4], 4, dest)
            for file, expected in [(dest, "aXcY"), (base, "abcd")]:
                with pymupdf.open(file) as doc:
                    self.assertEqual("".join(p.get_text().strip() for p in doc), expected)
