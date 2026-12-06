"""Helpers every part of the app leans on: safe colors, one file under two names, the JSON stores."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from slicer_optimizer import fmt, paths, stores


class SafeColor(unittest.TestCase):
    def test_hex_colors_pass(self):
        for c in ("#FFFFFF", "#bf9573", "#1C1A18FF"):
            self.assertEqual(fmt.safe_color(c), c)

    def test_everything_else_is_dropped(self):
        for c in ("red", "#FFF", "#FFFFFF;position:fixed", '#FFFFFF" onmouseover="x', "#GGGGGG", "", None, 16777215,
                  "#FFFFFF\n", " #FFFFFF", "#FFFFFFF"):
            self.assertIsNone(fmt.safe_color(c), repr(c))


class SameFile(unittest.TestCase):
    def test_one_file_two_spellings(self):
        with tempfile.TemporaryDirectory() as d:
            a = Path(d) / "Lid.3mf"
            a.write_bytes(b"x")
            other = Path(d) / "lid.3mf"
            # on a volume that ignores case both names are the file; on one that doesn't, the second is missing
            self.assertEqual(paths.same_file(a, other), other.exists())
            self.assertTrue(paths.same_file(a, Path(d) / "." / "Lid.3mf"))
            link = Path(d) / "link.3mf"
            link.symlink_to(a)
            self.assertTrue(paths.same_file(a, link))

    def test_missing_or_different(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / "a.3mf", Path(d) / "b.3mf"
            a.write_bytes(b"x")
            self.assertFalse(paths.same_file(a, b))
            b.write_bytes(b"x")
            self.assertFalse(paths.same_file(a, b))


class Stores(unittest.TestCase):
    def test_round_trip_and_missing(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sub" / "runs.json"
            self.assertEqual(stores.read_json(p, {"runs": []}), {"runs": []})
            stores.write_json(p, {"runs": [1, 2]})
            self.assertEqual(stores.read_json(p, {}), {"runs": [1, 2]})
            self.assertEqual([f.name for f in p.parent.iterdir()], ["runs.json"])   # no temp file left

    def test_an_unreadable_store_is_set_aside_not_lost(self):
        for text in ("{", "", "[1, 2]"):
            with tempfile.TemporaryDirectory() as d:
                p = Path(d) / "prints.json"
                p.write_text(text)
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(stores.read_json(p, {"prints": []}, "print log"), {"prints": []})
                self.assertFalse(p.exists())
                kept = list(Path(d).glob("prints.json.bad-*"))
                self.assertEqual(len(kept), 1)
                self.assertEqual(kept[0].read_text(), text)
                self.assertIn("print log", err.getvalue())
                self.assertIn(str(p), err.getvalue())

    def test_a_failed_write_keeps_the_old_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            stores.write_json(p, {"ok": 1})
            with self.assertRaises(ValueError):
                stores.write_json(p, {"x": float("nan")}, allow_nan=False)
            self.assertEqual(json.loads(p.read_text()), {"ok": 1})
            self.assertEqual([f.name for f in Path(d).iterdir()], ["c.json"])


if __name__ == "__main__":
    unittest.main()
