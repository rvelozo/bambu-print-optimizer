"""Which slicer a project goes to, presets read per slicer, and the Snapmaker re-base plan.

The profile folders here are made up, in the slicers' layout
(profiles/<vendor>/<kind>/<name>.json), so nothing needs either app installed.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from slicer_optimizer import presets, rebase, slicers, slicing


def write(root: Path, vendor: str, kind: str, name: str, data: dict, bom: bool = False) -> None:
    d = root / vendor / kind
    d.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"name": name, **data})
    (d / f"{name}.json").write_text(("﻿" if bom else "") + text, encoding="utf-8")


class ProfilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bambu, self.snap = root / "bambu", root / "snap"
        write(self.bambu, "BBL", "machine", "Bambu Lab P2S 0.4 nozzle", {"printer_model": "Bambu Lab P2S"})
        # Snapmaker Orca also ships Bambu's printers in a BBL folder: those must not make a project its
        write(self.snap, "BBL", "machine", "Bambu Lab P2S 0.4 nozzle", {})
        write(self.snap, "Snapmaker", "machine", "fdm_U1", {"machine_tool_change_time": "5"})
        write(self.snap, "Snapmaker", "machine", "Snapmaker U1 (0.4 nozzle)",
              {"inherits": "fdm_U1", "nozzle_diameter": ["0.4"]})
        write(self.snap, "Snapmaker", "process", "fdm_process_U1", {"prime_volume": "45", "wall_loops": "2"}, bom=True)
        write(self.snap, "Snapmaker", "process", "0.20mm Standard @Snapmaker U1 (0.4 nozzle)",
              {"inherits": "fdm_process_U1", "layer_height": "0.2"})
        write(self.snap, "Snapmaker", "filament", "PLA @U1 base", {"filament_type": ["PLA"], "filament_colour": ["#F2754E"]})
        write(self.snap, "Snapmaker", "filament", "PLA @U1 0.4 nozzle",
              {"inherits": "PLA @U1 base", "renamed_from": "PLA @U1", "nozzle_temperature": ["220"]})
        self.env = mock.patch.dict(os.environ, {"BAMBU_STUDIO_PROFILES": str(self.bambu),
                                                "SNAPMAKER_ORCA_PROFILES": str(self.snap)})
        self.env.start()
        presets.clear_cache()
        self.u1 = {"printer_settings_id": "Snapmaker U1 (0.4 nozzle)", "print_settings_id": "my process",
                   "inherits_group": ["0.20mm Standard @Snapmaker U1 (0.4 nozzle)", "", "", ""],
                   "filament_settings_id": ["PLA @U1", "PLA @U1"], "filament_colour": ["#FFFFFF", "#1C1A18"],
                   "different_settings_to_system": ["sparse_infill_density", "", "", ""]}

    def tearDown(self):
        self.env.stop()
        presets.clear_cache()
        self.tmp.cleanup()

    def test_which_slicer(self):
        self.assertIs(slicers.for_project({"printer_settings_id": "Bambu Lab P2S 0.4 nozzle"}), slicers.BAMBU)
        self.assertIs(slicers.for_project(self.u1), slicers.SNAPMAKER)
        # a user printer preset: its system parent (the last of inherits_group) decides
        user = {**self.u1, "printer_settings_id": "my U1", "inherits_group": ["", "", "", "Snapmaker U1 (0.4 nozzle)"]}
        self.assertIs(slicers.for_project(user), slicers.SNAPMAKER)
        # neither app has the printer: the 3MF's Application line, else Bambu Studio as before 2.0
        self.assertIs(slicers.for_project({"printer_settings_id": "X"}, "Snapmaker_Orca-2.4.0"), slicers.SNAPMAKER)
        self.assertIs(slicers.for_project({"printer_settings_id": "X"}, "BambuStudio-02.08"), slicers.BAMBU)

    def test_presets_per_slicer_bom_renames_and_parents(self):
        self.assertEqual(presets.resolve("process", "0.20mm Standard @Snapmaker U1 (0.4 nozzle)", slicers.SNAPMAKER),
                         {"layer_height": "0.2", "prime_volume": "45", "wall_loops": "2"})   # read through a BOM
        self.assertIsNone(presets.resolve("process", "0.20mm Standard @Snapmaker U1 (0.4 nozzle)"))  # not Bambu's
        self.assertEqual(presets.find("filament", "PLA @U1", slicers.SNAPMAKER), "PLA @U1 0.4 nozzle")
        names = presets.system_names(self.u1, slicers.SNAPMAKER)
        self.assertEqual(names, {"process": "0.20mm Standard @Snapmaker U1 (0.4 nozzle)",
                                 "machine": "Snapmaker U1 (0.4 nozzle)",
                                 "filaments": ["PLA @U1 0.4 nozzle", "PLA @U1 0.4 nozzle"]})
        sp = presets.SystemPresets(self.u1, slicers.SNAPMAKER)
        self.assertTrue(sp.found)
        self.assertEqual(sp.process["prime_volume"], "45")

    def test_rebase_plan(self):
        defaults = {"prime_volume": "15", "max_bridge_length": "0", "nozzle_diameter": ["0.4"],
                    "filament_type": ["PLA"], "filament_colour": ["#F2754E"], "z_hop": ["0"], "print_settings_id": ""}
        with mock.patch.object(rebase, "_kinds", return_value={
                "process": frozenset({"prime_volume", "max_bridge_length", "wall_loops", "layer_height"}),
                "filament": frozenset({"filament_type", "filament_colour", "nozzle_temperature"}),
                "machine": frozenset({"nozzle_diameter", "z_hop", "machine_tool_change_time"})}):
            p = rebase.plan(self.u1, slicers.SNAPMAKER, defaults)
            # named as the project names them (the command line checks), filled from the current presets
            self.assertEqual(p["process"]["name"], "0.20mm Standard @Snapmaker U1 (0.4 nozzle)")
            self.assertEqual(p["process"]["prime_volume"], "45")          # the preset beats the built-in default
            self.assertEqual(p["process"]["max_bridge_length"], "0")      # no preset names it: built-in default
            self.assertNotIn("nozzle_diameter", p["process"])             # each file holds only its own kind
            self.assertEqual(p["machine"]["name"], "Snapmaker U1 (0.4 nozzle)")
            self.assertEqual(p["machine"]["z_hop"], ["0"])
            self.assertEqual([f["name"] for f in p["filaments"]], ["PLA @U1", "PLA @U1"])
            self.assertEqual([f["filament_colour"] for f in p["filaments"]], [["#FFFFFF"], ["#1C1A18"]])
            self.assertEqual(p["missing"], [])
            with tempfile.TemporaryDirectory() as d:
                args = rebase.arguments(self.u1, slicers.SNAPMAKER, defaults, Path(d))
                self.assertEqual(args[:2], ["--uptodate", "--uptodate-settings"])
                self.assertEqual(len(args[2].split(";")), 2)
                self.assertEqual(args[3], "--uptodate-filaments")
                self.assertEqual(len(args[4].split(";")), 2)
                self.assertTrue(all(Path(f).exists() for f in args[4].split(";")))
            # Bambu Studio projects are sliced as the file has them
            self.assertEqual(rebase.arguments(self.u1, slicers.BAMBU, defaults, Path(".")), [])


class TagsTest(unittest.TestCase):
    def test_tags_and_labels(self):
        self.assertIs(slicers.of_tag("02.08.02.61"), slicers.BAMBU)
        self.assertIs(slicers.of_tag("snapmaker-2.4.2-r1"), slicers.SNAPMAKER)
        self.assertEqual(slicers.label_of("02.08.02.61"), "Bambu Studio 02.08.02.61")
        self.assertEqual(slicers.label_of("snapmaker-2.4.2-r1"), "Snapmaker Orca 2.4.2")
        with mock.patch.dict(os.environ, {"SNAPMAKER_ORCA_VERSION": "2.4.2"}):
            self.assertEqual(slicers.SNAPMAKER.tag(), f"snapmaker-2.4.2-{slicers.REBASE}")
        with mock.patch.dict(os.environ, {"BAMBU_STUDIO_VERSION": "02.08.02.61"}):
            self.assertEqual(slicers.BAMBU.tag(), "02.08.02.61")             # unchanged from before 2.0

    def test_prune_keeps_each_slicers_installed_version(self):
        entries = [{"name": f"{'a' * 24}-p1-{v}", "version": v, "work": False, "created": 0, "bytes": 1, "path": None}
                   for v in ("02.08.02.61", "02.09.02.62", "snapmaker-2.4.2-r1", "snapmaker-2.4.0-r1")]
        names = {e["name"] for e in entries}
        plan = slicing.prune_plan(entries, names, {"bambu": "02.09.02.62", "snapmaker": "snapmaker-2.4.2-r1"}, days=30)
        self.assertEqual(sorted(why for _, why in plan), ["Bambu Studio 02.08.02.61", "Snapmaker Orca 2.4.0"])
        # only Bambu Studio's version known (as before 2.0): Snapmaker slices stay
        plan = slicing.prune_plan(entries, names, "02.09.02.62", days=30)
        self.assertEqual([why for _, why in plan], ["Bambu Studio 02.08.02.61"])


class VersionWithAMovedProgram(unittest.TestCase):
    """Slices are filed per version: a program or presets pointed elsewhere need their version said."""

    def test_the_apps_version_does_not_speak_for_another_program(self):
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("BAMBU_STUDIO_", "SNAPMAKER_ORCA_"))}
        with mock.patch.dict(os.environ, {**clean, "BAMBU_STUDIO_CLI": "/opt/other/bambu-studio"}, clear=True):
            self.assertEqual(slicers.BAMBU.needs_version(), "BAMBU_STUDIO_CLI")
            self.assertIsNone(slicers.BAMBU.tag())
            self.assertIn("set BAMBU_STUDIO_VERSION too", slicers.BAMBU.setup_hint())
            with self.assertRaises(slicing.SliceError) as e:
                slicing.studio_version(slicers.BAMBU)
            self.assertIn("BAMBU_STUDIO_VERSION", str(e.exception))
            os.environ["BAMBU_STUDIO_VERSION"] = "02.08.02.61"
            self.assertEqual(slicers.BAMBU.tag(), "02.08.02.61")
        # presets decide a re-based slice, so they count for Snapmaker Orca; Bambu Studio slices the file as it is
        with mock.patch.dict(os.environ, {**clean, "SNAPMAKER_ORCA_PROFILES": "/x", "BAMBU_STUDIO_PROFILES": "/y"}, clear=True):
            self.assertEqual(slicers.SNAPMAKER.needs_version(), "SNAPMAKER_ORCA_PROFILES")
            self.assertIsNone(slicers.BAMBU.needs_version())


class MeasuredTest(unittest.TestCase):
    def test_numbers_from_the_end_of_an_orca_gcode(self):
        with tempfile.TemporaryDirectory() as d:
            g = Path(d) / "plate_1.gcode"
            g.write_text("; HEADER_BLOCK_START\n; generated by Snapmaker Orca 2.4.2\n; HEADER_BLOCK_END\nG1 X1\n"
                         "; filament used [g] = 43.04, 121.64, 0.00, 158.25\n; total filament used [g] = 322.93\n"
                         "; total filament change = 1756\n; total layers count = 600\n"
                         "; estimated printing time (normal mode) = 1d 4h 45m 9s\n; CONFIG_BLOCK_START\n; a = 1\n"
                         "; CONFIG_BLOCK_END\n")
            m = slicing.measured_from_gcode(g)
        self.assertEqual(m["total_s"], 86400 + 4 * 3600 + 45 * 60 + 9)
        self.assertEqual(m["filament_g"], {"1": 43.04, "2": 121.64, "4": 158.25})   # unused slots left out
        self.assertEqual(m["grams"], 322.93)
        self.assertEqual((m["tool_changes"], m["layers"]), (1756, 600))
        self.assertEqual(m["feature_s"], {})

    def test_no_prime_tower_no_count_from_the_slicer(self):
        # the "total filament change" line is the prime tower's count: without a tower there is none,
        # and the change count must be unknown (the toolpaths give it), not zero (a 4-head plate read 0)
        with tempfile.TemporaryDirectory() as d:
            g = Path(d) / "plate_1.gcode"
            g.write_text("; HEADER_BLOCK_START\n; generated by Snapmaker Orca 2.4.2\n; HEADER_BLOCK_END\nG1 X1\n"
                         "; filament used [g] = 4.60, 14.56, 28.03, 7.52\n; total filament used [g] = 54.72\n"
                         "; total layers count = 654\n; estimated printing time (normal mode) = 4h 29m 7s\n"
                         "; CONFIG_BLOCK_START\n; a = 1\n; CONFIG_BLOCK_END\n")
            m = slicing.measured_from_gcode(g)
        self.assertIsNone(m["tool_changes"])
        self.assertEqual(m["total_s"], 4 * 3600 + 29 * 60 + 7)

    def test_a_cache_folder_with_the_record_in_meta(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / f"{'c' * 24}-p1-snapmaker-2.4.2-r1"
            folder.mkdir()
            self.assertFalse(slicing.folder_complete(folder))
            measured = {"source": "gcode", "total_s": 100.0, "model_s": 100.0, "grams": 2.0, "filament_g": {"1": 2.0},
                        "feature_s": {}, "objects": [], "warning": "", "tool_changes": 3, "layers": 10}
            (folder / "meta.json").write_text(json.dumps({"sha256": "c" * 64, "plate": 1, "samples": [
                {"total_s": 100.0, "grams": 2.0, "feature_s": {}, "wall_s": 4.0},
                {"total_s": 101.0, "grams": 2.0, "feature_s": {}, "wall_s": 4.0}], "measured": measured}))
            self.assertTrue(slicing.folder_complete(folder))           # no result.json needed
            res = slicing.load_result(folder, 1)
        self.assertEqual((res.total_s, res.grams, res.tool_changes, res.noise_s), (100.0, 2.0, 3, 1.0))
        self.assertEqual(res.version, "snapmaker-2.4.2-r1")
        self.assertEqual(res.filament_g, {1: 2.0})


if __name__ == "__main__":
    unittest.main()
