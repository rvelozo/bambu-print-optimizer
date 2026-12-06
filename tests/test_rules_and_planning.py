import json
import tempfile
import unittest
from pathlib import Path

from slicer_optimizer.slicing import SliceResult
from slicer_optimizer.project3mf import Change, Project, ProjectError
from slicer_optimizer.rules import Rules, check_settings, check_slice, load_rules
from slicer_optimizer.trial import plan_changes

from .fixtures import PRINT_SETTINGS, U1_SETTINGS, make_project
from .test_project3mf import StubPresets


def result(features):
    return SliceResult(plate=1, total_s=100, model_s=90, grams=10, feature_s=features, objects=[], sha256="x", wall_s=1)


class RulesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = make_project(Path(self.tmp.name) / "p.3mf")

    def tearDown(self):
        self.tmp.cleanup()

    def project_with(self, changes):
        p = Path(self.tmp.name) / "v.3mf"
        p.write_bytes(Project(self.path).build(changes))
        return Project(p)

    def test_clean_project_has_no_errors(self):
        f = check_settings(Project(self.path), Rules({"enable_support": "0"}))
        self.assertEqual([x for x in f if x.level == "error"], [])

    def test_object_and_print_wide_violations_are_located(self):
        pr = self.project_with([Change("enable_support", "1", "7"), Change("enable_support", "1")])
        errors = [x for x in check_settings(pr, Rules({"enable_support": "0"})) if x.level == "error"]
        self.assertEqual(sorted(e.where for e in errors), ["plate 2, object 7 (rail.stl)", "print-wide"])

    def test_supports_warned_without_a_rule(self):
        pr = self.project_with([Change("enable_support", "1", "4")])
        warn = [x for x in check_settings(pr, Rules()) if x.level == "warning"]
        self.assertEqual(len(warn), 1)
        self.assertIn("object 4", warn[0].where)

    def test_forbidden_feature_prefix(self):
        r = Rules(forbid_features=["Support"])
        self.assertEqual(check_slice(result({"Outer wall": 10, "Support interface": 0}), r), [])
        self.assertEqual(len(check_slice(result({"Outer wall": 10, "Support interface": 3.2}), r)), 1)

    def test_rules_file_next_to_project(self):
        (Path(self.tmp.name) / "slicer-rules.json").write_text(json.dumps({"require": {"enable_support": 0}}))
        self.assertEqual(load_rules(self.path).require, {"enable_support": "0"})
        (Path(self.tmp.name) / "p.rules.json").write_text(json.dumps({"forbid_features": ["Support"]}))
        self.assertEqual(load_rules(self.path).forbid_features, ["Support"])
        (Path(self.tmp.name) / "bad.json").write_text(json.dumps({"requir": {}}))
        with self.assertRaises(ValueError):
            load_rules(self.path, Path(self.tmp.name) / "bad.json")

    def test_a_rules_file_of_another_shape_is_refused_in_words(self):
        # these ended in a traceback (AttributeError: 'list' object has no attribute 'get')
        f = Path(self.tmp.name) / "r.json"
        for text, says in (("[]", "must be a JSON object"), ('{"require": ["enable_support"]}', '"require" must be'),
                           ('{"require": {"enable_support": {"is": 0}}}', '"require" must be'),
                           ('{"forbid_features": "Support"}', '"forbid_features" must be'),
                           ('{"forbid_features": [1]}', '"forbid_features" must be'), ("{nope", "not valid JSON")):
            f.write_text(text)
            with self.assertRaisesRegex(ValueError, says, msg=text) as c:
                load_rules(self.path, f)
            self.assertIn("r.json", str(c.exception))

    def test_true_and_false_mean_1_and_0(self):
        # str(False) is "False": {"enable_support": false} failed a project that has it off
        f = Path(self.tmp.name) / "r.json"
        f.write_text(json.dumps({"require": {"enable_support": False, "top_shell_layers": 5}}))
        rules = load_rules(self.path, f)
        self.assertEqual(rules.require, {"enable_support": "0", "top_shell_layers": "5"})
        self.assertEqual([x for x in check_settings(Project(self.path, presets=StubPresets()), rules) if x.level == "error"], [])

    def variants_project(self, **settings):
        """A P2S project as Bambu Studio saves it: one value per nozzle variant, the standard nozzle installed."""
        p = make_project(Path(self.tmp.name) / "variants.3mf", {
            **PRINT_SETTINGS, "print_extruder_variant": ["Direct Drive Standard", "Direct Drive High Flow", "Direct Drive E3D High Flow"],
            "extruder_type": ["Direct Drive"], "nozzle_volume_type": ["Standard"], **settings})
        return Project(p, presets=StubPresets())

    def errors(self, project, require):
        return [x.message for x in check_settings(project, Rules(require)) if x.level == "error"]

    def test_the_installed_variants_value_is_the_one_that_counts(self):
        # Bambu's own 0.20mm Standard @BBL P2S: outer wall 200 on the standard nozzle, 500 on the
        # high-flow ones. The rule "200" failed on the raw list ['200', '500', '500'].
        pr = self.variants_project(outer_wall_speed=["200", "500", "500"])
        self.assertEqual(pr.active(pr.print_settings["outer_wall_speed"]), "200")
        self.assertEqual(self.errors(pr, {"outer_wall_speed": "200"}), [])
        self.assertEqual(self.errors(pr, {"outer_wall_speed": "500"}), ["outer_wall_speed = 200 (rule: 500)"])
        high_flow = self.variants_project(outer_wall_speed=["200", "500", "500"], nozzle_volume_type=["High Flow"])
        self.assertEqual(self.errors(high_flow, {"outer_wall_speed": "500"}), [])

    def test_a_filament_setting_is_checked_for_every_slot(self):
        pr = self.variants_project()  # filament_max_volumetric_speed 16, 12: one per slot
        self.assertEqual(self.errors(pr, {"filament_max_volumetric_speed": "16"}),
                         ["filament_max_volumetric_speed = 16, 12 (rule: 16)"])
        # one per slot and variant: the installed variant's value of each slot
        per_variant = self.variants_project(filament_max_volumetric_speed=["16", "30", "30", "16", "40", "40"])
        self.assertEqual(self.errors(per_variant, {"filament_max_volumetric_speed": "16"}), [])
        # two filaments on a printer with two variants (a U1): still one per slot, not one per variant
        u1 = Project(make_project(Path(self.tmp.name) / "u1.3mf", {
            **U1_SETTINGS, "filament_settings_id": ["PLA A", "PLA B"], "filament_max_volumetric_speed": ["15", "21"]}),
            presets=StubPresets())
        self.assertEqual(self.errors(u1, {"filament_max_volumetric_speed": "15"}),
                         ["filament_max_volumetric_speed = 15, 21 (rule: 15)"])

    def test_an_objects_own_value_for_the_installed_variant(self):
        pr = self.project_with([Change("small_perimeter_speed", "80%", "7")])  # written as 80%,nil,nil
        pr = Project(pr.path, presets=StubPresets())
        self.assertEqual(len(self.errors(pr, {"small_perimeter_speed": "50%"})), 2)  # object 7, and the lid's part
        self.assertEqual(self.errors(pr, {"small_perimeter_speed": "80%"}), ["small_perimeter_speed = 50% (rule: 80%)"])
        # the lid's part says 80%,nil,nil: 80% on the standard nozzle, nothing of its own on the others
        standard = self.variants_project()
        self.assertEqual(len(self.errors(standard, {"small_perimeter_speed": "50%"})), 1)
        high_flow = self.variants_project(nozzle_volume_type=["High Flow"])
        self.assertEqual(self.errors(high_flow, {"small_perimeter_speed": "50%"}), [])

    def test_features_the_slicer_didnt_report(self):
        # Snapmaker Orca reports no time per feature. With nothing to look in, "no Support" passed
        # for every slice, and `check --slice` said "no supports".
        r = Rules(forbid_features=["Support"])
        orca = result({})
        cant = check_slice(orca, r)
        self.assertEqual([(x.level, "can't be checked" in x.message) for x in cant], [("error", True)])
        found = check_slice(orca, r, {"Outer wall": 10.0, "Support": 41.5, "Support interface": 3.2})
        self.assertEqual(len(found), 1)
        self.assertIn("Support 42 s", found[0].message)
        self.assertEqual(check_slice(orca, r, {"Outer wall": 10.0}), [])
        self.assertEqual(check_slice(orca, Rules()), [])  # nothing forbidden: nothing to check


class PlanningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pr = Project(make_project(Path(self.tmp.name) / "p.3mf"), presets=StubPresets())

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_targets_every_object_on_the_plate(self):
        planned = plan_changes(self.pr, 2, [("top_shell_layers", "3")])
        self.assertEqual([p.change.object_id for p in planned], ["6", "7"])
        self.assertFalse(any(p.noop for p in planned))

    def test_value_already_in_effect_is_a_noop(self):
        planned = plan_changes(self.pr, 1, [("sparse_infill_density", "12%"), ("top_shell_layers", "5")])
        self.assertEqual([p.noop for p in planned], [True, True])
        planned = plan_changes(self.pr, 1, [("bridge_speed", "50")])
        self.assertTrue(planned[0].noop)

    def test_system_default_is_labelled(self):
        planned = plan_changes(self.pr, 2, [("top_shell_layers", "3")])
        self.assertEqual(planned[0].before, "5 (print-wide = system default)")
        planned = plan_changes(self.pr, 1, [("sparse_infill_density", "10%")])
        self.assertEqual(planned[0].before, "12% (object)")

    def test_part_level_value_is_flagged(self):
        planned = plan_changes(self.pr, 1, [("small_perimeter_speed", "80%")])
        self.assertFalse(planned[0].noop)
        self.assertIn("part-level value overrides", planned[0].before)

    def test_print_wide_and_unknown_keys(self):
        planned = plan_changes(self.pr, 1, [("top_shell_layers", "3")], print_wide=True)
        self.assertEqual(planned[0].change, Change("top_shell_layers", "3", None))
        with self.assertRaises(ProjectError):
            plan_changes(self.pr, 1, [("top_shel_layers", "3")])
        with self.assertRaises(ProjectError):
            plan_changes(self.pr, 9, [("top_shell_layers", "3")])

    def test_object_by_name(self):
        planned = plan_changes(self.pr, 2, [("top_shell_layers", "3")], object_refs=["rail.stl"])
        self.assertEqual([p.change.object_id for p in planned], ["6", "7"])


if __name__ == "__main__":
    unittest.main()
