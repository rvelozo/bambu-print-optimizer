"""The analysis kept next to a slice (analysis-v<N>.json and layers-v<N>.bin): written whole,
rebuilt when it can't be trusted, and without what earlier versions left behind."""

import gzip
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from slicer_optimizer import layers

from .test_gcode import HEADER

LAYER = ("; CHANGE_LAYER\n; Z_HEIGHT: {z:.1f}\n; LAYER_HEIGHT: 0.2\n; FEATURE: Outer wall\n; LINE_WIDTH: 0.4\n"
         "G1 X0 Y0 F6000\nG1 X20 Y0 E1\nG1 X20 Y20 E1\nG1 X0 Y20 E1\nG1 X0 Y0 E1\nG1 X5 Y5\n")


def slice_folder(folder: Path, n_layers: int = 3) -> Path:
    """A cache folder as a slice leaves it: the plate's G-code, gzipped."""
    with gzip.open(folder / "plate_1.gcode.gz", "wt") as f:
        f.write(HEADER + "M83\n" + "".join(LAYER.format(z=0.2 * k) for k in range(1, n_layers + 1)))
    return folder


class StoredAnalysisTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = slice_folder(Path(self.tmp.name))
        self.first = layers.load_or_build(self.folder, 1)
        _, self.ajson, self.abin = layers.paths(self.folder, 1)
        self.json_bytes, self.bin_bytes = self.ajson.read_bytes(), self.abin.read_bytes()

    def tearDown(self):
        self.tmp.cleanup()

    def names(self):
        return sorted(p.name for p in self.folder.iterdir())

    def assert_whole(self):
        an = layers.load_or_build(self.folder, 1)
        self.assertEqual(len(an["layers"]), 4)
        self.assertEqual(json.loads(self.ajson.read_text())["version"], layers.VERSION)
        self.assertEqual(self.abin.read_bytes(), self.bin_bytes)
        self.assertEqual(self.names(), [f"analysis-v{layers.VERSION}.json", f"layers-v{layers.VERSION}.bin", "plate_1.gcode.gz"])
        return an

    def test_built_once_then_read(self):
        with mock.patch.object(layers, "build", side_effect=AssertionError("read the G-code again")):
            again = layers.load_or_build(self.folder, 1)
        self.assertEqual(again, json.loads(self.json_bytes))
        self.assertEqual(again["bin_bytes"], len(self.bin_bytes))
        self.assert_whole()

    def test_a_json_cut_short_is_rebuilt(self):
        # a write that stopped half way used to fail every later read of this slice (JSONDecodeError)
        for part in (self.json_bytes[: len(self.json_bytes) * 6 // 10], b"", b"\xff\xfe not text", b"[1, 2]", b"null"):
            self.ajson.write_bytes(part)
            self.assert_whole()

    def test_a_bin_of_the_wrong_size_is_rebuilt(self):
        # it used to be served: a layer's header promised segments its body didn't have
        for part in (self.bin_bytes[: len(self.bin_bytes) // 2], b"", self.bin_bytes + b"\0\0\0\0"):
            self.abin.write_bytes(part)
            an = self.assert_whole()
            last = an["layers"][-1]
            blob = layers.layer_blob(self.folder, 1, an, last["index"])
            self.assertEqual(len(blob), 8 + 4 * (last["ext_count"] * 11 + last["travel_count"] * 5))

    def test_a_missing_file_of_the_pair_is_rebuilt(self):
        for gone in (self.ajson, self.abin):
            gone.unlink()
            self.assert_whole()

    def test_a_json_of_another_version_under_this_name_is_not_used(self):
        self.ajson.write_text(json.dumps({**json.loads(self.json_bytes), "version": layers.VERSION - 1}))
        self.assertEqual(self.assert_whole()["version"], layers.VERSION)

    def test_without_the_gcode_a_damaged_pair_says_so(self):
        (self.folder / "plate_1.gcode.gz").unlink()
        self.assertEqual(len(layers.load_or_build(self.folder, 1)["layers"]), 4)   # the pair is whole: no G-code needed
        self.ajson.write_bytes(b"{")
        with self.assertRaises(FileNotFoundError):
            layers.load_or_build(self.folder, 1)

    def test_the_json_comes_last_and_nothing_half_written_stays(self):
        self.ajson.unlink()
        self.abin.unlink()
        with mock.patch.object(layers.stores, "write_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                layers.load_or_build(self.folder, 1)
        self.assertEqual(self.names(), [f"layers-v{layers.VERSION}.bin", "plate_1.gcode.gz"])   # no JSON: not a pair yet
        with mock.patch.object(layers.os, "replace", side_effect=OSError("disk full")):
            self.abin.unlink()
            with self.assertRaises(OSError):
                layers.load_or_build(self.folder, 1)
        self.assertEqual(self.names(), ["plate_1.gcode.gz"])                                    # its temporary file is gone
        self.assert_whole()

    def test_a_number_a_browser_cannot_parse_is_refused(self):
        self.ajson.unlink()
        real = layers.build

        def with_nan(a, **kw):
            analysis, blob = real(a, **kw)
            analysis["total_s"] = float("nan")
            return analysis, blob
        with mock.patch.object(layers, "build", with_nan):
            with self.assertRaisesRegex(ValueError, "isn't finite"):
                layers.load_or_build(self.folder, 1)
        self.assertFalse(self.ajson.exists())
        self.assert_whole()

    def test_what_earlier_versions_left_is_removed(self):
        old = [f"analysis-v{layers.VERSION - 1}.json", f"layers-v{layers.VERSION - 1}.bin", "analysis-v6.json",
               "layers-v6.bin", f"layers-v{layers.VERSION - 1}.tmp"]
        kept = [f"analysis-v{layers.VERSION + 1}.json", f"layers-v{layers.VERSION + 1}.bin",   # a newer app's
                "result.json", "meta.json", "cli.log", "analysis-vX.json", "my-analysis-v1.json"]
        for name in old + kept:
            (self.folder / name).write_text("x")
        layers.load_or_build(self.folder, 1)
        self.assertTrue(all((self.folder / n).exists() for n in old))      # reading a whole pair changes nothing
        self.ajson.unlink()
        layers.load_or_build(self.folder, 1)                               # a build cleans up
        self.assertEqual([n for n in old if (self.folder / n).exists()], [])
        self.assertEqual([n for n in kept if not (self.folder / n).exists()], [])
        self.assertEqual(self.abin.read_bytes(), self.bin_bytes)

    def test_temporary_files_of_dead_builds_go_those_of_running_ones_stay(self):
        dead = self.folder / f".layers-v{layers.VERSION}.bin.abc123.tmp"
        running = self.folder / f".analysis-v{layers.VERSION}.json.def456.tmp"
        for f in (dead, running):
            f.write_text("x")
        long_ago = time.time() - layers.STALE_TEMP_S - 60
        os.utime(dead, (long_ago, long_ago))
        self.ajson.unlink()
        layers.load_or_build(self.folder, 1)
        self.assertFalse(dead.exists())
        self.assertTrue(running.exists())

    def test_builds_at_the_same_time_all_succeed(self):
        # The app and the command line share the cache. Every build wrote the .bin through one
        # "layers-v13.tmp": of three builds of one folder, one failed in 6 of 12 tries
        # (FileNotFoundError), and the run was marked as an error with its analysis on disk.
        n = 8
        real = layers.build
        for attempt in range(5):
            self.ajson.unlink()
            self.abin.unlink()
            together = threading.Barrier(n)

            def build_then_wait(a, **kw):
                out = real(a, **kw)
                together.wait(10)   # every builder reaches the writing at once
                return out
            results, errors = [], []

            def run():
                try:
                    results.append(layers.load_or_build(self.folder, 1))
                except Exception as e:   # noqa: BLE001 - the test reports whatever a builder hit
                    errors.append(e)
            with mock.patch.object(layers, "build", build_then_wait):
                threads = [threading.Thread(target=run) for _ in range(n)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(30)
            self.assertEqual(errors, [])
            self.assertEqual(len(results), n)
            self.assert_whole()


class LayerBlobTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = slice_folder(Path(self.tmp.name))
        self.an = layers.load_or_build(self.folder, 1)

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_a_layer_the_analysis_has(self):
        # -1 used to hand back the last layer, and one past the end was an uncaught IndexError
        for index in (-1, -4, 4, 10 ** 6, True, 1.0, "1", None):
            with self.assertRaises(layers.NoSuchLayer, msg=repr(index)) as caught:
                layers.layer_blob(self.folder, 1, self.an, index)
            self.assertIsInstance(caught.exception, IndexError)
            self.assertIsInstance(caught.exception, ValueError)   # what the app's routes answer as a bad request
        self.assertIn("layers 0 to 3", str(caught.exception))

    def test_every_layer_it_has(self):
        for index, layer in enumerate(self.an["layers"]):
            blob = layers.layer_blob(self.folder, 1, self.an, index)
            self.assertEqual(len(blob), 8 + 4 * (layer["ext_count"] * 11 + layer["travel_count"] * 5))


if __name__ == "__main__":
    unittest.main()
