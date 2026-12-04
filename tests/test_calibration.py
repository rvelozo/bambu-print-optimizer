"""Test-print records: which values have been shown to look right, and how they're kept."""

import json
import tempfile
import unittest
from pathlib import Path

from slicer_optimizer import calibration

P = "Snapmaker U1 (0.4 nozzle)"
WHITE = calibration.filament_id("PLA @U1", "#ffffff")
TAN = calibration.filament_id("PLA @U1", "#BF9573")
BROWN = calibration.filament_id("PLA @U1", "#795A4D")


def rec(kind, surface, value, verdict, base=None, printer=P):
    return {"kind": kind, "printer": printer, "surface": surface, "base": base, "value": float(value), "verdict": verdict}


class Floors(unittest.TestCase):
    def test_filament_id_ignores_case_of_the_color(self):
        self.assertEqual(WHITE, "PLA @U1|#FFFFFF")
        self.assertEqual(calibration.filament_id(None, None), "?|?")

    def test_smallest_good_value(self):
        r = [rec("color_depth", WHITE, 3, "good", BROWN), rec("color_depth", WHITE, 2, "good", BROWN),
             rec("color_depth", WHITE, 1, "shows_core", BROWN)]
        self.assertEqual(calibration.floor(r, "color_depth", P, WHITE, BROWN), 2)

    def test_a_failure_above_a_good_value_makes_it_doubtful(self):
        r = [rec("color_depth", WHITE, 1, "good", BROWN), rec("color_depth", WHITE, 2, "shows_core", BROWN)]
        self.assertIsNone(calibration.floor(r, "color_depth", P, WHITE, BROWN))
        r.append(rec("color_depth", WHITE, 3, "good", BROWN))
        self.assertEqual(calibration.floor(r, "color_depth", P, WHITE, BROWN), 3)

    def test_records_count_only_for_their_printer_core_and_kind(self):
        r = [rec("color_depth", WHITE, 1, "good", TAN), rec("color_depth", WHITE, 1, "good", BROWN, printer="other"),
             rec("prime_volume", WHITE, 1, "good")]
        self.assertIsNone(calibration.floor(r, "color_depth", P, WHITE, BROWN))

    def test_plate_floor_needs_every_color(self):
        r = [rec("color_depth", WHITE, 2, "good", BROWN), rec("color_depth", TAN, 1, "good", BROWN)]
        self.assertEqual(calibration.plate_floor(r, "color_depth", P, [WHITE, TAN], BROWN), 2)
        third = calibration.filament_id("PLA @U1", "#1C1A18")
        self.assertIsNone(calibration.plate_floor(r, "color_depth", P, [WHITE, TAN, third], BROWN))
        self.assertIsNone(calibration.plate_floor(r, "color_depth", P, [], BROWN))

    def test_proven(self):
        r = [rec("color_depth", WHITE, 2, "good", BROWN), rec("prime_volume", WHITE, 15, "good")]
        self.assertTrue(calibration.proven(0, "color_depth", [], P, [WHITE], BROWN))       # no limit: nothing to test
        self.assertTrue(calibration.proven(3, "color_depth", r, P, [WHITE], BROWN))
        self.assertTrue(calibration.proven(2, "color_depth", r, P, [WHITE], BROWN))
        self.assertFalse(calibration.proven(1, "color_depth", r, P, [WHITE], BROWN))
        self.assertTrue(calibration.proven(45, "prime_volume", [], P, [WHITE], safe=45))  # the file's own value
        self.assertTrue(calibration.proven(15, "prime_volume", r, P, [WHITE]))
        self.assertFalse(calibration.proven(10, "prime_volume", r, P, [WHITE]))


class Store(unittest.TestCase):
    def test_add_reload_remove(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "sub" / "calibration.json"
            store = calibration.Calibrations(path)
            a = store.add("color_depth", P, WHITE, 2, "good", BROWN, "crisp", {"surface": {"name": "PLA @U1"}})
            store.add("prime_volume", "other", WHITE, 15, "bad")
            again = calibration.Calibrations(path)
            self.assertEqual([r["id"] for r in again.for_printer(P)], [a["id"]])
            self.assertEqual(again.for_printer(P)[0]["value"], 2.0)
            again.remove(a["id"])
            self.assertEqual(calibration.Calibrations(path).for_printer(P), [])
            self.assertEqual(len(json.loads(path.read_text())["records"]), 1)

    def test_refuses_unknown_kinds_and_results(self):
        with tempfile.TemporaryDirectory() as d:
            store = calibration.Calibrations(Path(d) / "c.json")
            with self.assertRaises(ValueError):
                store.add("layer_height", P, WHITE, 2, "good")
            with self.assertRaises(ValueError):
                store.add("color_depth", P, WHITE, 2, "fine")

    def test_a_damaged_file_starts_empty(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.json"
            path.write_text("{not json")
            self.assertEqual(calibration.Calibrations(path).records, [])

    def test_copies_are_handed_out(self):
        with tempfile.TemporaryDirectory() as d:
            store = calibration.Calibrations(Path(d) / "c.json")
            store.add("color_depth", P, WHITE, 2, "good", BROWN)
            store.for_printer(P)[0]["value"] = 99
            self.assertEqual(store.for_printer(P)[0]["value"], 2.0)


if __name__ == "__main__":
    unittest.main()
