"""Trials from the command line, with a stand-in for the slicer: what is refused before slicing, and
the diagnosis of a change that shows no effect."""

import hashlib
import io
import json
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from slicer_optimizer import slicing, trial
from slicer_optimizer.project3mf import Project, ProjectError

from .fixtures import make_project

ON = {1: ["4"], 2: ["6", "7"]}


def infill_slicer(data, plate, **kw):
    """Each object on the plate prints at its own infill, else at the print-wide one; nothing else matters."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        ps = json.loads(z.read("Metadata/project_settings.config"))
        xml = z.read("Metadata/model_settings.config").decode()
    t = 1000.0
    for oid in ON[plate]:
        own = re.search(r'key="sparse_infill_density" value="(\d+)%"', re.search(rf'<object id="{oid}">.*?<part', xml, flags=re.S).group(0))
        t += float(own.group(1)) if own else float(ps["sparse_infill_density"].rstrip("%"))
    return slicing.SliceResult(plate, t, t - 10, t / 100, {"Sparse infill": t}, [], hashlib.sha256(data).hexdigest(), 1.0,
                               samples=2, noise_s=0.0)


class TrialTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pr = Project(make_project(Path(self.tmp.name) / "p.3mf"))
        self.slicer = mock.patch.object(slicing, "slice_bytes", infill_slicer)
        self.slicer.start()

    def tearDown(self):
        self.slicer.stop()
        self.tmp.cleanup()

    def test_an_object_of_another_plate_is_refused(self):
        with self.assertRaises(ProjectError) as e:      # lid.stl is object 4, on plate 1
            trial.plan_changes(self.pr, 2, [("sparse_infill_density", "30%")], object_refs=["lid.stl"])
        self.assertIn("is not on plate 2", str(e.exception))
        self.assertIn("is on plate 1", str(e.exception))
        # a name on the plate still finds its objects, and only those
        planned = trial.plan_changes(self.pr, 2, [("sparse_infill_density", "30%")], object_refs=["rail.stl"])
        self.assertEqual([p.change.object_id for p in planned], ["6", "7"])

    def test_ignored_per_object_names_the_projects_slicer(self):
        def deaf(data, plate, **kw):        # a slicer that ignores every per-object infill
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                t = 1000.0 + float(json.loads(z.read("Metadata/project_settings.config"))["sparse_infill_density"].rstrip("%"))
            return slicing.SliceResult(plate, t, t - 10, t / 100, {"Sparse infill": t}, [], hashlib.sha256(data).hexdigest(), 1.0,
                                       samples=2, noise_s=0.0)
        planned = trial.plan_changes(self.pr, 2, [("sparse_infill_density", "30%")])
        with mock.patch.object(slicing, "slice_bytes", deaf):
            t = trial.run_trial(self.pr, 2, planned)
        self.assertTrue(t.diagnosis.startswith(f"ignored per object: {self.pr.slicer.name} did not apply"))

    def test_a_setting_the_project_lacks(self):
        with self.assertRaises(ProjectError) as e:      # it read "already in effect"
            trial.plan_changes(self.pr, 1, [("no_such_setting", "1")], print_wide=True, allow_unknown=True)
        self.assertIn("can't be set print-wide", str(e.exception))
        # per object it is written as given; with no effect the trial says so (it ended in "unknown setting")
        planned = trial.plan_changes(self.pr, 1, [("no_such_setting", "1")], allow_unknown=True)
        t = trial.run_trial(self.pr, 1, planned)
        self.assertTrue(t.diagnosis.startswith("no effect on this plate"))
        self.assertIsNone(t.print_wide_check)


if __name__ == "__main__":
    unittest.main()
