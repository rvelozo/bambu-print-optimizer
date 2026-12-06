"""The test plate: built from the project's settings, readable by the paint examiner, and (with
Snapmaker Orca) sliced to what the hand-made column plate of 03/12 sliced to."""

import io
import json
import math
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

from slicer_optimizer import paint, testplate
from slicer_optimizer.project3mf import Project, ProjectError
from tests.fixtures import U1_SETTINGS

SETTINGS = dict(U1_SETTINGS, printable_area=["0.5x1", "270.5x1", "270.5x271", "0.5x271"],
                wipe_tower_x=["15"], wipe_tower_y=["206.752"], prime_tower_width="30")


class U1Presets:
    """The U1's process preset as far as these tests go: prime volume 45, as Snapmaker Orca ships it."""
    process = {"prime_volume": "45"}
    found = True
    slicer = None

    def group(self, key):
        return "process" if key in self.process else None

    def process_default(self, key):
        return self.process.get(key)


def make(**kw):
    args = dict(settings_raw=json.dumps(SETTINGS, indent=4).encode(), application="Snapmaker_Orca-2.4.2", core=4,
                surfaces=[1, 2], depths=[0, 2, 3], presets=U1Presets())
    args.update(kw)
    return testplate.make(**args)


class Build(unittest.TestCase):
    def test_same_inputs_same_bytes(self):
        self.assertEqual(make().data, make().data)
        self.assertNotEqual(make().data, make(depths=[0, 1]).data)

    def test_columns_and_their_settings(self):
        plate = make()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "t.3mf"
            path.write_bytes(plate.data)
            project = Project(path)
            objs = project.objects_on_plate(1)
        self.assertEqual([o.name for o in objs], ["Color depth: no limit (0)", "Color depth: 2 mm", "Color depth: 3 mm"])
        self.assertEqual({o.extruder for o in objs}, {"4"})
        self.assertEqual([o.overrides["mmu_segmented_region_max_width"] for o in objs], ["0", "2", "3"])
        self.assertEqual(project.print_settings["prime_volume"], "45")      # the project's own
        self.assertEqual([c["lines"] for c in plate.describe()["columns"]], [0, 2, 3])
        self.assertEqual(plate.height_mm, 16.0)

    def test_the_paint_reads_back(self):
        result = paint.examine(make().data, 1, 0.2)
        self.assertEqual(result["unreadable_mm2"], 0)
        by = {f["slot"]: f for f in result["by_filament"]}
        self.assertEqual(sorted(by), [1, 2, 4])
        # white on the lower zone's 40 layers, tan on the upper's: one color over the core per layer
        self.assertEqual([by[s]["layers"] for s in (1, 2, 4)], [40, 40, 80])
        self.assertEqual(result["colors_per_layer"], {"2": 80})
        self.assertEqual(by[1]["side_mm2"], by[1]["area_mm2"])           # walls only
        self.assertEqual(by[4]["top_mm2"], by[4]["bottom_mm2"])          # the core closes top and bottom
        # the same plate sliced to 80 tool changes on 03/12; the examiner predicts it exactly
        self.assertEqual(result["predicted_tool_changes"], 80)

    def test_closed_column_of_the_right_volume(self):
        V, T, vol = testplate.column_mesh(2, [1, 2, 3], 4)
        exact = math.pi * testplate.A * testplate.B * 24.0
        self.assertTrue(0.985 * exact < vol < exact)
        self.assertEqual({t[3] for t in T}, {1, 2, 3, 4})

    def test_prime_volume_for_the_test(self):
        plate = make(prime_volume="15")
        with zipfile.ZipFile(io.BytesIO(plate.data)) as z:
            settings = json.loads(z.read("Metadata/project_settings.config"))
        self.assertEqual(settings["prime_volume"], "15")
        self.assertEqual(plate.describe()["prime_volume"], "15")
        # listed among the project's changed settings: Snapmaker Orca prints the preset's 45 for a
        # setting that isn't (the plate "at 20" sliced to 22.50 g, tower 8.80 g, the same as at 45)
        self.assertEqual(settings["different_settings_to_system"][0], "prime_volume;sparse_infill_density")
        self.assertEqual(make(prime_volume="15").data, plate.data)             # still the same bytes every time
        back = json.loads(zipfile.ZipFile(io.BytesIO(make(prime_volume="45").data)).read("Metadata/project_settings.config"))
        self.assertEqual(back["different_settings_to_system"][0], "sparse_infill_density")   # the preset's own value: no change to list

    def test_a_prime_volume_the_slicer_would_not_use_is_refused(self):
        self.assertEqual(testplate.purge_floor(SETTINGS, [4, 1, 2]), 15.0)
        for bad in ("10", "nan", "inf", "0", "x"):                 # 10 is below the filaments' minimal purge of 15
            with self.assertRaises(ProjectError, msg=bad):
                make(prime_volume=bad)

    def test_whole_numbers_only(self):
        for kw in ({"core": True}, {"core": 4.0}, {"surfaces": [1.9, 2]}, {"depths": [2.7]}, {"depths": ["x"]}, {"depths": [True]}):
            with self.assertRaises(ProjectError, msg=kw):
                make(**kw)

    def test_refusals(self):
        for kw in ({"core": 9}, {"surfaces": []}, {"surfaces": [4]}, {"surfaces": [1, 1]}, {"surfaces": [1, 2, 3, 5, 6]},
                   {"depths": [4]}, {"depths": []}, {"prime_volume": "-1"}):
            with self.assertRaises(ProjectError, msg=kw):
                make(**kw)

    def test_stays_clear_of_the_prime_tower(self):
        centered = dict(SETTINGS, wipe_tower_x=["125"])
        plate = make(settings_raw=json.dumps(centered).encode())
        with zipfile.ZipFile(io.BytesIO(plate.data)) as z:
            model = z.read("3D/3dmodel.model").decode()
        x = float(model.split('transform="1 0 0 0 1 0 0 0 1 ')[1].split()[0])
        self.assertTrue(x + testplate.A < 125 - 5 or x - testplate.A > 125 + 30 + 5, x)

    def test_too_big_for_the_bed(self):
        small = dict(SETTINGS, printable_area=["0x0", "60x0", "60x60", "0x60"])
        with self.assertRaises(ProjectError):
            make(settings_raw=json.dumps(small).encode(), depths=[0, 1, 2, 3])

    def test_save(self):
        plate = make()
        with tempfile.TemporaryDirectory() as d:
            path = testplate.save(plate, Path(d) / "test")
            self.assertEqual(path.name, "test.3mf")
            self.assertEqual(path.read_bytes(), plate.data)
            with self.assertRaises(ProjectError):
                testplate.save(plate, path)
            testplate.save(plate, path, overwrite=True)
            self.assertEqual([f.name for f in Path(d).iterdir()], ["test.3mf"])   # no temporary file left behind

    def test_never_saved_over_the_project_it_was_made_from(self):
        plate = make()
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "Owl.3mf"
            source.write_bytes(b"the project")
            (Path(d) / "Owl.tmp").write_bytes(b"someone's file")       # "<name>.tmp" used to be written over
            for dest in (source, Path(d) / "sub" / ".." / "Owl.3mf", Path(d) / "Owl"):
                with self.assertRaises(ProjectError, msg=dest):
                    testplate.save(plate, dest, overwrite=True, source=source)   # even when a dialog said "replace"
            self.assertEqual(source.read_bytes(), b"the project")
            testplate.save(plate, Path(d) / "Owl - color test.3mf", overwrite=True, source=source)
            self.assertEqual((Path(d) / "Owl.tmp").read_bytes(), b"someone's file")


class SlicedLikeTheHandMadePlate(unittest.TestCase):
    """Built from the owl's own settings, sliced through the app's pipeline (re-based, as the
    Snapmaker Orca window would): the numbers of the hand-made plate, which it equals mesh for mesh."""

    def test_owl_settings(self):
        from slicer_optimizer import slicers, slicing
        owl = Path(os.environ.get("SLICER_OPT_OWL", "/nonexistent/owl.3mf"))
        if not (slicers.SNAPMAKER.installed() and owl.exists()):
            self.skipTest("needs Snapmaker Orca and SLICER_OPT_OWL")
        project = Project(owl)
        plate = testplate.make(project._print_raw, project.application, 4, [1, 2], [0, 2, 3], at=(135.5, 126))
        res = slicing.slice_bytes(plate.data, 1)
        self.assertEqual(res.total_s, 4855.0)          # 1h20m55s
        self.assertAlmostEqual(res.grams, 22.50, places=2)
        self.assertEqual(res.tool_changes, 80)
        self.assertEqual({k: round(v, 2) for k, v in res.filament_g.items()}, {1: 4.47, 2: 3.94, 4: 14.09})


if __name__ == "__main__":
    unittest.main()
