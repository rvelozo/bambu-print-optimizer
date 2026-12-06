"""What a re-based (Snapmaker Orca) project is sliced with: the value the app calls current, the
presets a slice could not be brought up to date with, and print-wide changes that must stick.

Made-up profile folders, as in test_slicers: nothing needs either app installed.
"""

import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from slicer_optimizer import presets, rebase, search, slicers, slicing, trial
from slicer_optimizer.project3mf import Change, Project

from .fixtures import PRINT_SETTINGS, U1_SETTINGS, make_project

S = slicers.SNAPMAKER
PROCESS = "0.20mm Standard @Snapmaker U1 (0.4 nozzle)"
DEFAULTS = {"max_bridge_length": "0", "overhang_totally_speed": ["10"], "filament_flow_ratio": ["1"]}
KINDS = {"process": frozenset({"prime_volume", "max_bridge_length", "sparse_infill_density", "outer_wall_speed",
                               "overhang_totally_speed", "bridge_speed"}),
         "filament": frozenset({"filament_minimal_purge_on_wipe_tower", "filament_flow_ratio", "filament_colour"}),
         "machine": frozenset({"nozzle_volume_type", "printer_flow_support", "nozzle_diameter"})}


def write(root: Path, kind: str, name: str, data: dict) -> None:
    d = root / "Snapmaker" / kind
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.json").write_text(json.dumps({"name": name, **data}))


def settings_of(data: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return json.loads(z.read("Metadata/project_settings.config"))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.snap = self.root / "snap"
        write(self.snap, "machine", "Snapmaker U1 (0.4 nozzle)",
              {"nozzle_volume_type": ["standard"], "printer_flow_support": ["standard", "high_flow"]})
        # the installed preset says 30 where the file (saved by an older version) holds 45, and its
        # per-variant lists are as long as it likes
        write(self.snap, "process", PROCESS, {"prime_volume": "30", "sparse_infill_density": "15%",
                                              "outer_wall_speed": ["200", "500"], "bridge_speed": "50",
                                              "overhang_totally_speed": "50"})
        write(self.snap, "filament", "PLA @U1", {"filament_minimal_purge_on_wipe_tower": ["20"]})
        self.patches = [
            mock.patch.dict(os.environ, {"SNAPMAKER_ORCA_PROFILES": str(self.snap), "SNAPMAKER_ORCA_VERSION": "2.4.2",
                                         "BAMBU_STUDIO_PROFILES": str(self.root / "none")}),
            mock.patch.object(rebase, "_kinds", return_value=KINDS),
            mock.patch.object(slicing, "builtin_defaults", return_value=DEFAULTS)]
        for p in self.patches:
            p.start()
        presets.clear_cache()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        presets.clear_cache()
        self.tmp.cleanup()

    def project(self, **changed) -> Project:
        return Project(make_project(self.root / f"u1-{len(list(self.root.iterdir()))}.3mf", {**U1_SETTINGS, **changed}))


class WhatIsSliced(Base):
    def test_the_installed_presets_value_unless_the_project_lists_the_setting(self):
        pr = self.project(bridge_speed=["50", "50"])
        self.assertIs(pr.slicer, S)
        self.assertEqual(pr.print_settings["prime_volume"], "45")
        self.assertEqual(pr.used("prime_volume"), "30")              # not the project's own change: the preset's
        self.assertEqual(pr.used("sparse_infill_density"), "8%")     # listed as its own: the file's
        self.assertEqual(pr.used("max_bridge_length"), "0")          # no preset names it: the built-in default
        self.assertEqual(pr.used("mmu_segmented_region_max_width"), "0")   # in no preset file: the file's
        self.assertEqual(pr.used("overhang_totally_speed"), ["10"])  # dropped from every file by the slicer
        self.assertEqual(pr.used("print_settings_id"), U1_SETTINGS["print_settings_id"])
        self.assertEqual(pr.used("filament_colour"), U1_SETTINGS["filament_colour"])   # the project's colors
        self.assertEqual(pr.used("bridge_speed"), "50")              # differs from the file in length only
        self.assertEqual(pr.active(pr.used("bridge_speed"), "bridge_speed"), pr.active(["50", "50"], "bridge_speed"))
        self.assertEqual(pr.effective("prime_volume", pr.object("4")), ("30", "print-wide"))

    def test_filament_settings_slot_by_slot(self):
        diff = ["sparse_infill_density", "", "filament_minimal_purge_on_wipe_tower", "", "", ""]
        pr = self.project(filament_minimal_purge_on_wipe_tower=["15", "40", "15", "15"], different_settings_to_system=diff)
        # slot 2 keeps its own value, the others take their preset's
        self.assertEqual(pr.used("filament_minimal_purge_on_wipe_tower"), ["20", "40", "20", "20"])
        self.assertEqual(pr.used("filament_flow_ratio"), ["1", "1", "1", "1"])

    def test_agrees_with_the_files_the_slicer_is_given(self):
        pr = self.project()
        plan = rebase.plan(pr.print_settings, S, DEFAULTS)
        own = set(pr.print_settings["different_settings_to_system"][0].split(";"))
        for kind in ("machine", "process"):
            for key, value in plan[kind].items():
                if key in own or key in rebase.LEGACY_IGNORED or key in ("name", "type", "from", "instantiation"):
                    continue
                self.assertEqual(pr.used(key), value, key)

    def test_a_preset_that_is_not_installed_leaves_the_files_values(self):
        pr = self.project(inherits_group=["", "", "", "", "", ""])     # "0.2mm layer height, ..." is nobody's preset
        self.assertEqual(pr.used("prime_volume"), "45")
        self.assertEqual(pr.used("nozzle_volume_type"), ["standard"])   # the printer is still brought up to date
        self.assertEqual(rebase.missing(pr.print_settings, S), ["process 0.2mm layer height, 2 walls and 8% infill"])

    def test_bambu_projects_read_the_file(self):
        pr = Project(make_project(self.root / "p.3mf"))
        self.assertIs(pr.slicer, slicers.BAMBU)
        for key, value in PRINT_SETTINGS.items():
            self.assertEqual(pr.used(key), value)
        self.assertEqual(rebase.missing(pr.print_settings, slicers.BAMBU), [])


class Missing(Base):
    def test_what_is_left_as_the_file_has_it(self):
        self.assertEqual(rebase.missing(U1_SETTINGS, S), [])
        ids = ["PLA @U1", "My PLA", "PLA @U1", "PLA @U1"]
        src = rebase.sources({**U1_SETTINGS, "filament_settings_id": ids}, S)
        self.assertIsNone(src["filaments"])          # the command line takes all four or none
        self.assertEqual(src["missing"], ["filament 2 My PLA",
                                          "the other filaments too (their presets are taken all together or not at all)"])
        neither = {**U1_SETTINGS, "printer_settings_id": "My printer", "inherits_group": [""] * 6}
        src = rebase.sources(neither, S)
        self.assertEqual(src["missing"][:2], ["printer My printer", "process 0.2mm layer height, 2 walls and 8% infill"])
        self.assertIn("the filaments too", src["missing"][2])
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(rebase.arguments(neither, S, DEFAULTS, Path(d)), [])


class CurrentValuesAndChanges(Base):
    def test_current_is_what_is_sliced(self):
        pr = self.project()
        self.assertEqual(search.current_value(pr, 1, "prime_volume", "print-wide"), "30")
        self.assertEqual(search.current_value(pr, 1, "prime_volume", "object"), "30")
        # the file's own 45 is a change (it was skipped as "already in effect"); the preset's 30 is none
        self.assertEqual(search.changes_for(pr, 1, {"prime_volume": "30"}), [])
        self.assertEqual(search.changes_for(pr, 1, {"prime_volume": "45"}),
                         [{"key": "prime_volume", "value": "45", "object_id": None}])
        plan = {p.change.value: p.noop for v in ("30", "45")
                for p in trial.plan_changes(pr, 1, [("prime_volume", v)], print_wide=True)}
        self.assertEqual(plan, {"30": True, "45": False})

    def test_asking_for_the_files_own_value_makes_it_stick(self):
        pr = self.project()
        cfg = settings_of(pr.build([Change("prime_volume", "45")]))
        self.assertEqual(cfg["prime_volume"], "45")
        self.assertIn("prime_volume", cfg["different_settings_to_system"][0].split(";"))   # or the re-base undoes it
        self.assertEqual(Project(self.root / "x.3mf", data=pr.build([Change("prime_volume", "45")])).used("prime_volume"), "45")

    def test_variants_follow_the_rebase(self):
        pr = self.project(nozzle_volume_type=["standard"] * 4)
        self.assertEqual(pr.variants(), ["standard", "high_flow"])
        self.assertEqual(pr.variant_index(), 0)
        self.assertEqual(pr.active(pr.used("outer_wall_speed"), "outer_wall_speed"), "200")


class PresetsFollowTheSlicer(Base):
    def test_an_update_while_the_app_runs(self):
        pr = self.project()
        self.assertEqual(rebase.plan(U1_SETTINGS, S, {})["process"]["prime_volume"], "30")
        self.assertEqual(pr.used("prime_volume"), "30")
        write(self.snap, "process", PROCESS, {"prime_volume": "25"})
        os.environ["SNAPMAKER_ORCA_VERSION"] = "2.5.0"
        slicers.forget_stamps()            # the look at the slicer's files stands for a second
        self.assertEqual(S.tag(), f"snapmaker-2.5.0-{slicers.REBASE}")
        self.assertEqual(rebase.plan(U1_SETTINGS, S, {})["process"]["prime_volume"], "25")
        self.assertEqual(pr.used("prime_volume"), "25")
        self.assertEqual(pr.presets.process["prime_volume"], "25")

    def test_installed_after_the_first_look(self):
        later = self.root / "later"
        os.environ["SNAPMAKER_ORCA_PROFILES"] = str(later)
        presets.clear_cache()
        self.assertIsNone(presets.find("machine", "Snapmaker U1 (0.4 nozzle)", S))   # looked: nothing there yet
        os.rename(self.snap, later)
        slicers.forget_stamps()
        with tempfile.TemporaryDirectory() as d:
            args = rebase.arguments(U1_SETTINGS, S, DEFAULTS, Path(d))
            self.assertEqual([Path(f).name for f in args[2].split(";")], ["uptodate-machine.json", "uptodate-process.json"])
        self.assertEqual(rebase.missing(U1_SETTINGS, S), [])


if __name__ == "__main__":
    unittest.main()
