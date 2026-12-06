import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from slicer_optimizer.prints import PrintLog, parse_duration


class DurationTest(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(parse_duration("2h10m"), 7800)
        self.assertEqual(parse_duration("2h 10m 30s"), 7830)
        self.assertEqual(parse_duration("2:10"), 7800)
        self.assertEqual(parse_duration("2:10:30"), 7830)
        self.assertEqual(parse_duration("130m"), 7800)
        self.assertEqual(parse_duration("45min"), 2700)
        self.assertEqual(parse_duration("7800"), 7800)
        self.assertEqual(parse_duration(90), 90)
        with self.assertRaises(ValueError):
            parse_duration("soon")

    def test_only_real_numbers(self):
        # float() reads these, and they went into the log; a browser can't read NaN back from JSON
        for text in ("nan", "inf", "-inf", "1e999", "NaN", "nan:10", float("nan"), float("inf"), True):
            with self.assertRaises(ValueError, msg=repr(text)):
                parse_duration(text)


class PrintLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = PrintLog(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def entry(self, predicted, actual, outcome="ok", **kw):
        return self.log.add({"printer": "P2S", "filament": "PLA Lite", "predicted_s": predicted, "actual_s": actual,
                             "predicted_g": 100, "actual_g": kw.pop("grams", 101), "outcome": outcome, **kw})

    def test_calibration_uses_finished_prints_only(self):
        self.entry(3600, "1h02m")       # +3.3 %
        self.entry(7200, "2h06m")       # +5 %
        self.entry(3600, "1h30m", outcome="failed")
        cal = self.log.calibration()
        self.assertEqual(len(cal), 1)
        t = cal[0]["time"]
        self.assertEqual(t["n"], 2)
        self.assertAlmostEqual(t["ratio"], (62 / 60 + 126 / 120) / 2, places=6)
        self.assertAlmostEqual(cal[0]["weight"]["ratio"], 1.01, places=6)

    def test_persists_and_removes(self):
        e = self.entry(3600, "1h", kind="test", issues=["adhesion", ""], note="front right corner lifted")
        again = PrintLog(Path(self.tmp.name))
        self.assertEqual(again.items[0]["issues"], ["adhesion"])
        self.assertEqual(again.items[0]["kind"], "test")
        self.assertTrue(again.remove(e["id"]))
        self.assertEqual(PrintLog(Path(self.tmp.name)).items, [])

    def test_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            self.entry(3600, "1h", outcome="great")
        with self.assertRaises(ValueError):
            self.entry(3600, "0")

    def test_rejects_numbers_that_are_no_times_or_weights(self):
        for bad in ({"actual": "nan"}, {"actual": "inf"}, {"actual": "-10m"}, {"actual": -600},
                    {"actual": "1h", "grams": "nan"}, {"actual": "1h", "grams": float("inf")},
                    {"actual": "1h", "grams": -5}, {"actual": "1h", "grams": 0}, {"actual": "1h", "grams": "heavy"}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.entry(3600, bad.pop("actual"), **bad)
        with self.assertRaises(ValueError):
            self.entry(3600, "1h", issues="adhesion")  # a word, not a list of them
        with self.assertRaises(ValueError):
            self.entry(3600, "1h", kind="<b>")
        self.assertEqual(self.log.items, [])
        self.assertFalse((Path(self.tmp.name) / "prints.json").exists())  # nothing was written

    def test_the_app_and_the_command_line_share_the_file(self):
        # Each keeps the log in its own process. The app read it once, so an entry `slicer-opt log`
        # added wasn't on the page, and the next print logged in the page wrote the file without it.
        app, cli = self.log, PrintLog(Path(self.tmp.name))
        from_cli = cli.add({"plate": 1, "actual_s": "2h10m", "predicted_s": 7000, "outcome": "ok"})
        self.assertEqual([p["id"] for p in app.items], [from_cli["id"]])  # the page lists it
        from_app = app.add({"plate": 2, "actual_s": "1h", "predicted_s": 3500, "outcome": "ok"})
        on_disk = json.loads((Path(self.tmp.name) / "prints.json").read_text())["prints"]
        self.assertEqual([p["id"] for p in on_disk], [from_cli["id"], from_app["id"]])  # and it's still there
        self.assertTrue(cli.remove(from_app["id"]))
        self.assertEqual([p["id"] for p in app.items], [from_cli["id"]])

    def test_an_unreadable_log_is_set_aside(self):
        # It kept the project from opening, and the whole app from starting when a slice was waiting
        f = Path(self.tmp.name) / "prints.json"
        for broken in ("", "{", "[]", '{"prints": 3}'):
            f.write_text(broken)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                log = PrintLog(Path(self.tmp.name))
                self.assertEqual(log.items, [], broken)
            if broken != '{"prints": 3}':  # that one is valid JSON of the right shape: read as empty, left alone
                self.assertIn("print log", err.getvalue())
                kept = [p for p in Path(self.tmp.name).iterdir() if p.name.startswith("prints.json.bad-")]
                self.assertEqual([p.read_text() for p in kept], [broken])
                kept[0].unlink()
            f.unlink(missing_ok=True)

    def test_numbers_a_browser_cant_read_are_dropped_from_an_old_log(self):
        # written before nan was refused: the Prints tab got NaN in its JSON and showed nothing
        (Path(self.tmp.name) / "prints.json").write_text(
            '{"prints": [{"id": "a", "created": 1, "outcome": "ok", "actual_s": NaN, "actual_g": Infinity, "predicted_s": 100}]}')
        log = PrintLog(Path(self.tmp.name))
        self.assertEqual((log.items[0]["actual_s"], log.items[0]["actual_g"]), (None, None))
        json.dumps(log.items, allow_nan=False)
        self.assertTrue(log.remove("a"))  # and it can be removed: saving works again


if __name__ == "__main__":
    unittest.main()
