"""slice_bytes around a stand-in for the slicer's command line: the cache record, two callers wanting
the same bytes, stops against crashes, and a slicer that says it worked without the files to show."""

import json
import os
import signal
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from slicer_optimizer import presets, slicers, slicing

STAND_IN = r'''#!%s
import json, os, signal, sys, time
args = sys.argv[1:]
with open(os.environ["STAND_IN_LOG"], "a") as f:
    f.write(" ".join(a for a in args if a.startswith("--")) + "\n")
mode = os.environ.get("STAND_IN_MODE", "ok")
if "--export-3mf" in args:
    sys.exit(1)
plate = int(args[args.index("--slice") + 1])
out = args[args.index("--outputdir") + 1]
if mode == "slow":
    time.sleep(float(os.environ.get("STAND_IN_SLEEP", "1")))
if mode == "crash":
    os.kill(os.getpid(), signal.SIGSEGV)
if mode == "bad-text":
    sys.stdout.buffer.write(b"object \xff\xfe loaded\n"); sys.stdout.flush()
json.dump({"return_code": 0, "sliced_plates": [{"id": plate, "total_predication": 100.0, "main_predication": 90.0,
           "filaments": [{"id": 1, "total_used_g": 5.0}], "feature_type_times": {"Outer wall": 90.0}}]},
          open("result.json", "w"))
if mode != "no-gcode":
    open(os.path.join(out, "plate_%%d.gcode" %% plate), "w").write("; stand-in\nG1 X1\n")
''' % sys.executable


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        cli = root / "stand-in"
        cli.write_text(STAND_IN)
        cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
        self.log = root / "runs.log"
        self.patches = [
            mock.patch.dict(os.environ, {"BAMBU_STUDIO_CLI": str(cli), "BAMBU_STUDIO_VERSION": "99.0", "STAND_IN_LOG": str(self.log),
                                         "SNAPMAKER_ORCA_CLI": str(cli), "SNAPMAKER_ORCA_VERSION": "9.9",
                                         "SNAPMAKER_ORCA_PROFILES": str(root / "none"), "BAMBU_STUDIO_PROFILES": str(root / "none")}),
            mock.patch.object(slicing, "CACHE", root / "cache"),
            mock.patch.object(slicing, "LOCK", root / "slicing.lock")]   # this test's own turn-taking
        for p in self.patches:
            p.start()
        os.environ.pop("STAND_IN_MODE", None)
        presets.clear_cache()
        self.slices = root / "cache" / "slices"

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        presets.clear_cache()
        self.tmp.cleanup()

    def runs(self) -> int:
        return len([l for l in self.log.read_text().splitlines() if "--slice" in l]) if self.log.exists() else 0

    def slice(self, data=b"project", **kw):
        return slicing.slice_bytes(data, 1, slicer=slicers.BAMBU, **kw)

    def folders(self):
        return sorted(p.name for p in self.slices.iterdir())


class TheRecord(Base):
    def test_a_record_cut_short_is_sliced_again_not_an_error_forever(self):
        first = self.slice()
        (first.folder / "meta.json").write_text("")      # a full disk, or a kill between open and write
        again = self.slice()
        self.assertFalse(again.cached)
        self.assertEqual(self.runs(), 2)
        self.assertTrue(self.slice().cached)
        self.assertEqual([f for f in os.listdir(first.folder) if f.endswith(".tmp")], [])

    def test_an_answer_from_the_cache_leaves_the_record_alone(self):
        first = self.slice()
        before = (first.folder / "meta.json").read_bytes()
        old = time.time() - 40 * 86400
        meta = json.loads(before)
        (first.folder / "meta.json").write_text(json.dumps({**meta, "created": old}))
        self.assertTrue(self.slice().cached)
        self.assertEqual(json.loads((first.folder / "meta.json").read_text())["created"], old)
        # and still counts as used now, so pruning leaves it alone
        entry = next(e for e in slicing.cache_entries() if e["name"] == first.folder.name)
        self.assertGreater(entry["created"], time.time() - 60)

    def test_a_baseline_stopped_in_its_second_slice_keeps_the_first(self):
        os.environ.update(STAND_IN_MODE="slow", STAND_IN_SLEEP="1.5")

        def stop_the_second():
            while self.runs() < 2:
                time.sleep(0.02)
            time.sleep(0.3)
            slicing.stop_all()
        threading.Thread(target=stop_the_second, daemon=True).start()
        with self.assertRaises(slicing.SliceError) as stopped:
            self.slice(repeats=2)
        self.assertIn("was stopped", str(stopped.exception))
        folder = self.slices / self.folders()[0]
        self.assertTrue(slicing.folder_complete(folder))
        os.environ["STAND_IN_MODE"] = "ok"
        res = self.slice(repeats=2)
        self.assertEqual((self.runs(), res.samples, res.cached), (3, 2, True))   # one more slice, not two

    def test_samples_carry_the_spread_in_grams(self):
        res = self.slice(repeats=2)
        self.assertEqual((res.samples, res.noise_s, res.noise_g, res.tolerance_g), (2, 0.0, 0.0, 0.005))


class TwoCallers(Base):
    def test_the_same_bytes_are_sliced_once(self):
        os.environ.update(STAND_IN_MODE="slow", STAND_IN_SLEEP="1")
        got = {}

        def ask(name):
            got[name] = self.slice()
        a = threading.Thread(target=ask, args=("a",))
        a.start()
        while not list(self.slices.glob("work-*")) if self.slices.exists() else True:
            time.sleep(0.02)                     # a is slicing; nothing is in the cache yet
        b = threading.Thread(target=ask, args=("b",))
        b.start()
        a.join()
        b.join()
        self.assertEqual(self.runs(), 1)
        self.assertEqual(sorted(r.cached for r in got.values()), [False, True])
        self.assertEqual(got["a"].folder, got["b"].folder)
        self.assertEqual(self.folders(), [got["a"].folder.name])

    def test_the_work_folder_is_made_when_the_turn_comes(self):
        fd = os.open(slicing.LOCK, os.O_RDWR | os.O_CREAT, 0o644)
        self.assertTrue(slicing.paths.try_lock(fd))            # someone else is slicing
        t = threading.Thread(target=self.slice)
        t.start()
        time.sleep(0.7)
        waiting = list(self.slices.glob("work-*")) if self.slices.exists() else []
        os.close(fd)
        t.join()
        self.assertEqual(waiting, [])       # nothing for an age-based cleanup to take from under the wait
        self.assertEqual(self.runs(), 1)

    def test_a_forced_slice_swaps_the_folder_in(self):
        first = self.slice()
        (first.folder / "analysis.bin").write_text("of the first slice")
        again = self.slice(use_cache=False)
        self.assertEqual((again.samples, again.cached), (2, False))
        self.assertFalse((again.folder / "analysis.bin").exists())   # the G-code is new: so is what was read from it
        self.assertEqual(self.folders(), [first.folder.name])


class HowASliceEnds(Base):
    def test_crashed_is_not_stopped(self):
        os.environ["STAND_IN_MODE"] = "crash"
        with self.assertRaises(slicing.SliceError) as e:
            self.slice()
        self.assertIn("Bambu Studio crashed while slicing plate 1 (signal SIGSEGV)", str(e.exception))
        self.assertNotIn("was stopped", str(e.exception))
        self.assertEqual(self.folders(), [])

    def test_no_gcode_is_not_a_slice(self):
        os.environ["STAND_IN_MODE"] = "no-gcode"
        with self.assertRaises(slicing.SliceError) as e:
            self.slice()
        self.assertIn("wrote no G-code", str(e.exception))
        self.assertEqual(self.folders(), [])
        os.environ["STAND_IN_MODE"] = "ok"
        self.assertFalse(self.slice().cached)

    def test_a_log_that_is_not_text(self):
        os.environ["STAND_IN_MODE"] = "bad-text"
        res = self.slice()
        self.assertEqual(res.total_s, 100.0)
        self.assertIn("loaded", (res.folder / "cli.log").read_text())


class BuiltInDefaults(Base):
    def exports(self) -> int:
        return len([l for l in self.log.read_text().splitlines() if "--export-3mf" in l]) if self.log.exists() else 0

    def test_a_failed_export_is_not_tried_for_every_setting(self):
        for _ in range(5):
            self.assertEqual(slicing.builtin_defaults(slicers.BAMBU), {})
        self.assertEqual(self.exports(), 1)

    def test_two_threads_asking_at_once(self):
        (slicing.CACHE).mkdir(parents=True)
        errors = []

        def export(slicer):
            time.sleep(0.2)
            return {"layer_height": "0.2"}

        def ask():
            try:
                self.assertEqual(slicing.builtin_defaults(slicers.BAMBU), {"layer_height": "0.2"})
            except Exception as e:     # a FileNotFoundError, when both wrote and moved one .tmp
                errors.append(e)
        with mock.patch.object(slicing, "_export_defaults", side_effect=export) as exported:
            threads = [threading.Thread(target=ask) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual((errors, exported.call_count), ([], 1))
        self.assertEqual(json.loads((slicing.CACHE / "builtin-defaults-99.0.json").read_text()), {"layer_height": "0.2"})

    def test_no_rebase_without_them(self):
        with mock.patch.object(slicing.slicers, "for_bytes", return_value=slicers.SNAPMAKER), \
                mock.patch("slicer_optimizer.rebase.sources", return_value={"machine": ("m", "m"), "process": None,
                                                                            "filaments": None, "missing": ["process P"]}):
            with self.assertRaises(slicing.SliceError) as e:
                slicing.slice_bytes(b"u1 project", 1)
        self.assertIn("built-in settings", str(e.exception))
        self.assertEqual(self.runs(), 0)


class RebaseMissing(Base):
    """What a slice was not brought up to date with travels with it, and decides whether it still answers."""

    def slice_u1(self, missing):
        gcode = "; estimated printing time (normal mode) = 1m 40s\n; filament used [g] = 5.00\n; CONFIG_BLOCK_START\n; CONFIG_BLOCK_END\n"

        def run(data, plate, timeout, slicer):
            work = Path(tempfile.mkdtemp(prefix="work-", dir=self.slices))
            (work / "plate_1.gcode").write_text(gcode)
            self.ran += 1
            return work, slicing.measured_from_gcode(work / "plate_1.gcode"), "", 1.0
        self.slices.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(slicing, "_rebase_missing", return_value=missing), mock.patch.object(slicing, "_run_cli", run):
            return slicing.slice_bytes(b"u1 project", 1, slicer=slicers.SNAPMAKER)

    def test_kept_restored_and_checked(self):
        self.ran = 0
        first = self.slice_u1(["process My process"])
        self.assertEqual(first.rebase_missing, ["process My process"])
        self.assertEqual(json.loads((first.folder / "meta.json").read_text())["rebase_missing"], ["process My process"])
        again = self.slice_u1(["process My process"])
        self.assertEqual((again.cached, again.rebase_missing, self.ran), (True, ["process My process"], 1))
        self.assertEqual(slicing.load_result(first.folder, 1).rebase_missing, ["process My process"])
        # the preset has been installed since: the slice made without it no longer answers
        now = self.slice_u1([])
        self.assertEqual((now.cached, now.rebase_missing, now.samples, self.ran), (False, [], 1, 2))

    def test_folders_from_before_read_as_nothing_missing(self):
        self.ran = 0
        first = self.slice_u1([])
        meta = json.loads((first.folder / "meta.json").read_text())
        del meta["rebase_missing"]
        (first.folder / "meta.json").write_text(json.dumps(meta))
        self.assertEqual(slicing.load_result(first.folder, 1).rebase_missing, [])
        self.assertTrue(self.slice_u1([]).cached)

    def test_bambu_records_are_as_before(self):
        res = self.slice()
        self.assertEqual(sorted(json.loads((res.folder / "meta.json").read_text())),
                         ["created", "measured", "plate", "samples", "sha256", "slicer", "version"])
        self.assertEqual(res.rebase_missing, [])


if __name__ == "__main__":
    unittest.main()
