"""Snapmaker Orca, end to end: the real command line on real U1 projects.

SLICER_OPT_COLUMNS points at a small painted test plate (three columns, depths
set per object); SLICER_OPT_OWL at a 2.5-million-triangle painted figurine whose
settings were saved by an older version, so the re-base matters (slow: about a
minute a slice and 5 GB of memory; needs SLICER_OPT_SLOW=1). Expected numbers
are what Snapmaker Orca 2.4.2's own app showed for the same files.
"""

import os
import unittest
from pathlib import Path

from slicer_optimizer import gcode, slicers, slicing

COLUMNS = Path(os.environ.get("SLICER_OPT_COLUMNS", "/nonexistent/columns.3mf"))
OWL = Path(os.environ.get("SLICER_OPT_OWL", "/nonexistent/owl.3mf"))
SLOW = os.environ.get("SLICER_OPT_SLOW") == "1"
HAVE = slicers.SNAPMAKER.installed()


@unittest.skipUnless(HAVE and COLUMNS.exists(), "needs Snapmaker Orca and the column test plate")
class ColumnPlate(unittest.TestCase):
    def test_slice_and_time_model(self):
        res = slicing.slice_file(COLUMNS, 1)
        self.assertTrue(res.version.startswith("snapmaker-"))
        self.assertEqual(res.total_s, 4855)                    # 1h20m55s, as the app shows it
        self.assertAlmostEqual(res.grams, 22.50, places=2)
        self.assertEqual(res.filament_g, {1: 4.47, 2: 3.94, 4: 14.09})
        self.assertEqual((res.tool_changes, res.layers), (80, 80))
        a = gcode.analyze(res.gcode_path)
        self.assertEqual(a.producer, "orca")
        self.assertLess(abs(a.bambu_total_s - res.total_s), 1.0)   # the header rounds to the second
        self.assertEqual(a.tool_changes, 80)
        self.assertEqual(len(a.layers) - 1, 80)


@unittest.skipUnless(HAVE and OWL.exists() and SLOW, "needs Snapmaker Orca, the owl and SLICER_OPT_SLOW=1")
class OwlAsTheAppSlicesIt(unittest.TestCase):
    def test_rebased_like_the_app(self):
        res = slicing.slice_file(OWL, 1)
        # The app: 441.70 g, 1d 4h 45m 9s (103,509 s). The command line's own repeats of the re-based
        # file spread over 0.16 g and 20 s (tree supports); as the file has it, it gives 462.24 g.
        self.assertLess(abs(res.grams - 441.70), 0.3)
        self.assertLess(abs(res.total_s - 103509), 40)
        self.assertEqual(res.tool_changes, 1756)
        self.assertEqual(res.layers, 600)


if __name__ == "__main__":
    unittest.main()
