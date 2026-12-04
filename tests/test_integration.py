"""Acceptance checks against the real Bambu Studio CLI and real project files.

Expected numbers were measured on 2026-10-12 with Bambu Studio 02.08.04.57
(docs/plan.md) and still hold with 02.08.02.61. A plate's absolute time
depends on the Bambu Studio version (the v7 lid: 8670.84 s with 02.08.04.57,
8663.40 s with 02.08.02.61), so baselines are checked against what Bambu
Studio reported for that slice, through the time model, and changes as
differences. Skipped when Bambu Studio or the files are missing. The panel
plates take 1-1.5 min each to slice, so they only run with SLICER_OPT_SLOW=1.
"""

import hashlib
import os
import re
import tempfile
import unittest
import zipfile
from pathlib import Path

from slicer_optimizer import slicing, layers, metrics, paths
from slicer_optimizer.project3mf import MODEL_SETTINGS, Project
from slicer_optimizer.rules import Rules, check_settings
from slicer_optimizer.trial import plan_changes, run_trial, save_variant
from . import check_time_model

# The reference project (see CLAUDE.md); set these to run the checks, they skip otherwise.
V6_DIR = Path(os.environ.get("SLICER_OPT_V6_DIR", "/nonexistent"))
V6 = V6_DIR / "painel silica.3mf"
V7 = Path(os.environ.get("SLICER_OPT_V7", "/nonexistent/gaveta_painel_v7.3mf"))
HAVE_CLI = slicing.cli_path().exists()
SLOW = os.environ.get("SLICER_OPT_SLOW") == "1"
NO_SUPPORTS = Rules({"enable_support": "0"})


def errors(project):
    return [f for f in check_settings(project, NO_SUPPORTS) if f.level == "error"]


@unittest.skipUnless(HAVE_CLI and V6.exists(), "needs Bambu Studio and the v6 project")
class V6Acceptance(unittest.TestCase):
    def test_lid_baseline(self):
        r = slicing.slice_file(V6, 2)
        self.assertEqual(r.version, paths.studio_version())
        check_time_model(self, r.folder, 2)
        self.assertEqual(r.support_s, 0)

    def test_lid_two_plus_two_with_bridge_100(self):
        pr = Project(V6)
        planned = plan_changes(pr, 2, [("top_shell_layers", "2"), ("bottom_shell_layers", "2"), ("bridge_speed", "100")])
        t = run_trial(pr, 2, planned)
        self.assertAlmostEqual(t.variant.total_s, 5872, delta=1)
        self.assertAlmostEqual(t.variant.grams, 68.64, delta=0.01)
        self.assertIsNone(t.diagnosis)

    def test_per_object_initial_layer_infill_speed_is_reported_ignored(self):
        pr = Project(V6)
        t = run_trial(pr, 2, plan_changes(pr, 2, [("initial_layer_infill_speed", "35")]))
        self.assertTrue(t.variant.same_as(t.base))
        self.assertTrue(t.diagnosis.startswith("ignored per object"), t.diagnosis)
        self.assertGreater(t.print_wide_check.total_s - t.base.total_s, 60)

    def test_support_rule_flags_the_three_v6_files(self):
        for name in ("painel silica.3mf", "painel silica - tampa otimizada.3mf", "painel silica - tampa 2+2.3mf"):
            found = errors(Project(V6_DIR / name))
            self.assertTrue(any("gaveta_painel_v6.stl" in f.where for f in found), (name, found))
        two_plus_two = errors(Project(V6_DIR / "painel silica - tampa 2+2.3mf"))
        self.assertIn("print-wide", [f.where for f in two_plus_two])
        self.assertEqual(sum("gaveta_trilho_v6.stl" in f.where for f in two_plus_two), 2)

    def test_saved_variant_is_the_sliced_file(self):
        pr = Project(V6)
        t = run_trial(pr, 2, plan_changes(pr, 2, [("sparse_infill_density", "10%")]))
        with tempfile.TemporaryDirectory() as d:
            dest, prov = save_variant(pr, t, Path(d) / "lid-10.3mf")
            self.assertEqual(hashlib.sha256(dest.read_bytes()).hexdigest(), t.variant.sha256)
            self.assertTrue(prov.exists())
            with zipfile.ZipFile(V6) as a, zipfile.ZipFile(dest) as b:
                self.assertEqual(a.namelist(), b.namelist())
                for i in a.infolist():
                    if i.filename != MODEL_SETTINGS:
                        j = b.getinfo(i.filename)
                        self.assertEqual((i.CRC, i.compress_type, i.date_time), (j.CRC, j.compress_type, j.date_time))
            lid = next(o for o in Project(dest).objects if o.name == "gaveta_tampa_v6.stl")
            self.assertEqual(lid.overrides["sparse_infill_density"], "10%")
            again = slicing.slice_file(dest, 2, use_cache=False)  # a real slice of the saved file
            self.assertFalse(again.cached)
            self.assertTrue(again.same_as(t.variant))


@unittest.skipUnless(HAVE_CLI and V7.exists(), "needs Bambu Studio and the v7 project")
class V7Acceptance(unittest.TestCase):
    def test_no_supports_anywhere(self):
        self.assertEqual(errors(Project(V7)), [])

    def test_lid_repeat_slices_are_identical(self):
        lid = slicing.slice_file(V7, 1, repeats=2)
        self.assertGreaterEqual(lid.samples, 2)
        self.assertEqual(lid.noise_s, 0)
        self.assertEqual(lid.tolerance_s, 0.5)

    def test_top_shell_layers_blocked_by_thickness(self):
        # top_shell_thickness = 1 mm already needs 5 layers, so 3 layers alone does nothing.
        pr = Project(V7)
        t = run_trial(pr, 1, plan_changes(pr, 1, [("top_shell_layers", "3")]))
        self.assertTrue(t.variant.same_as(t.base))
        self.assertTrue(t.diagnosis.startswith("blocked by top_shell_thickness = 1"), t.diagnosis)
        self.assertAlmostEqual(t.unblocked.total_s - t.base.total_s, -1179, delta=1)
        self.assertAlmostEqual(t.unblocked.grams - t.base.grams, -25.30, delta=0.01)

    def test_lid_and_rails_baseline(self):
        lid = slicing.slice_file(V7, 1)
        check_time_model(self, lid.folder, 1)
        rails = slicing.slice_file(V7, 2)
        check_time_model(self, rails.folder, 2)
        self.assertEqual(lid.support_s + rails.support_s, 0)

    def test_stiffness_proxy_rises_with_infill_on_the_rails(self):
        # Most of the rails' slab layers have sparse infill. A reference taken from the densest
        # half of them moved with the infill and read 88.2 / 82.2 / 79.0 % at 5 / 15 / 25 %.
        pr = Project(V7)
        got = []
        for density in ("5%", "15%", "25%"):
            data = pr.build([p.change for p in plan_changes(pr, 2, [("sparse_infill_density", density)])])
            got.append(metrics.stiffness_proxy(layers.load_or_build(slicing.slice_bytes(data, 2).folder, 2)))
        self.assertLess(got[0], got[1])
        self.assertLess(got[1], got[2])

    def test_ironing_keeps_the_layer_height(self):
        # Bambu tags ironing "; LAYER_HEIGHT: 0.0075". It covers the whole top, so it won the
        # length vote: the lid's top layer read 0.0075 mm and its stiffness 73.3 % instead of 94.6 %.
        pr = Project(V7)
        data = pr.build([p.change for p in plan_changes(pr, 1, [("ironing_type", "top")])])
        ironed = layers.load_or_build(slicing.slice_bytes(data, 1).folder, 1)
        plain = layers.load_or_build(slicing.slice_bytes(pr.source_bytes(), 1).folder, 1)
        self.assertGreater(ironed["feature_totals"]["Ironing"]["length_mm"], 0)
        self.assertEqual({l["h"] for l in ironed["layers"] if l["ext_count"]}, {0.2})
        self.assertAlmostEqual(metrics.stiffness_proxy(ironed), metrics.stiffness_proxy(plain), delta=0.001)

    @unittest.skipUnless(SLOW, "set SLICER_OPT_SLOW=1 to slice the panel")
    def test_panel_baseline(self):
        # The panel's time estimate is not repeatable: 14230.56-14244.35 s over four slices of
        # the same bytes with 02.08.04.57 (grams identical), so the time is checked against the
        # slice's own report.
        panel = slicing.slice_file(V7, 3)
        check_time_model(self, panel.folder, 3)
        self.assertAlmostEqual(panel.grams, 116.92, delta=0.01)  # the same with 02.08.04.57 and 02.08.02.61
        self.assertEqual(panel.support_s, 0)

    def test_assembly_information_survives_a_change(self):
        pr = Project(V7)
        data = pr.build([p.change for p in plan_changes(pr, 1, [("top_shell_layers", "3")])])
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "v.3mf"
            out.write_bytes(data)
            with zipfile.ZipFile(V7) as a, zipfile.ZipFile(out) as b:
                for name in ("Metadata/assembly_step.json", "Metadata/assembly_model.json", "3D/3dmodel.model"):
                    self.assertEqual(a.getinfo(name).CRC, b.getinfo(name).CRC, name)
                assemble = re.compile(r"<assemble>.*?</assemble>", re.S)
                self.assertEqual(assemble.search(a.read(MODEL_SETTINGS).decode()).group(0),
                                 assemble.search(b.read(MODEL_SETTINGS).decode()).group(0))


if __name__ == "__main__":
    unittest.main()
