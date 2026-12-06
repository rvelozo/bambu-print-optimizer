"""The command line on input that isn't what it hoped for, and the commands that remove things.

No slicer runs: where a command slices, a stub stands in, or the test checks that the
command stopped before it got there.
"""

import contextlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from slicer_optimizer import cli, layers, slicing
from slicer_optimizer.slicing import SliceResult

from .fixtures import MODEL_SETTINGS, PRINT_SETTINGS, U1_SETTINGS, make_project


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class BadInput(unittest.TestCase):
    """Each of these ended in a Python traceback (exit 1). Now: one line saying what's wrong, exit 2."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.project = make_project(self.root / "Part.3mf")

    def tearDown(self):
        self.tmp.cleanup()

    def broken(self, name, settings=None, model=None):
        with zipfile.ZipFile(self.root / name, "w") as z:
            z.writestr("Metadata/project_settings.config", settings or json.dumps(PRINT_SETTINGS))
            z.writestr("Metadata/model_settings.config", model or MODEL_SETTINGS)
        return str(self.root / name)

    def test_files_that_arent_projects(self):
        for path, says in ((str(self.root), "is a folder; give a .3mf file"),
                           (str(self.root / "nope.3mf"), "No such file"),
                           (self.broken("xml.3mf", model="<config><object id='1'></config>"), "xml.3mf: Metadata/model_settings.config is not well-formed XML"),
                           (self.broken("json.3mf", settings="{not json"), "json.3mf"),
                           (self.broken("list.3mf", settings="[1, 2]"), "list.3mf: Metadata/project_settings.config holds a list")):
            for command in (["info", path], ["check", path], ["prints", path]):
                code, out, err = run(*command)
                self.assertEqual((code, out), (2, ""), command)
                self.assertIn(says, err)
                self.assertEqual(err.count("\n"), 1, err)  # one line, no traceback

    def test_rules_files_of_another_shape(self):
        for text in ("[]", '{"require": ["enable_support"]}', "{nope"):
            (self.root / "r.json").write_text(text)
            code, _, err = run("check", str(self.project), "--rules", str(self.root / "r.json"))
            self.assertEqual((code, err.count("\n")), (2, 1), err)
            self.assertIn("r.json", err)

    def test_a_print_that_took_nan(self):
        # float() reads "nan" and "inf", so they went into the print log
        with mock.patch.object(slicing, "slice_file", side_effect=AssertionError("sliced before checking")):
            for args in (["--time", "nan"], ["--time", "inf"], ["--time", "2h", "--weight", "nan"],
                         ["--time", "2h", "--weight", "inf"], ["--time", "2h", "--weight=-5"], ["--time", "0"]):
                code, _, err = run("log", str(self.project), "--plate", "1", *args)
                self.assertEqual((code, err.count("\n")), (2, 1), args)

    def test_a_variant_is_never_saved_over_the_project_under_another_spelling(self):
        other = self.project.with_name("part.3MF")
        if not other.exists():
            self.skipTest("this volume tells part.3MF from Part.3mf")
        before = self.project.read_bytes()
        with mock.patch.object(slicing, "slice_bytes", side_effect=AssertionError("sliced before refusing")):
            code, _, err = run("try", str(self.project), "--plate", "1", "--set", "top_shell_layers=3",
                               "--save", str(other), "--overwrite")
        self.assertEqual(code, 2)
        self.assertIn("refusing to overwrite the source project", err)
        self.assertEqual(self.project.read_bytes(), before)


class CheckSlice(unittest.TestCase):
    """`check --slice` on a slice whose slicer reports no time per feature (Snapmaker Orca)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.project = make_project(self.root / "owl.3mf", U1_SETTINGS)
        (self.root / "owl.rules.json").write_text(json.dumps({"forbid_features": ["Support"]}))
        self.res = SliceResult(plate=1, total_s=3723.0, model_s=3723.0, grams=12.0, feature_s={}, objects=[],
                               sha256="0" * 64, wall_s=1.0, folder=self.root, version="snapmaker-2.4.2-r1")

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, time_by_feature):
        with mock.patch.object(slicing, "slice_file", return_value=self.res), \
                mock.patch.object(layers, "load_or_build", return_value={"time_by_feature": time_by_feature}):
            return run("check", str(self.project), "--slice", "--plate", "1")

    def test_supports_are_found_in_the_tools_own_reading(self):
        # it printed "ok plate 1: 1h02m03s, 12.00 g, no supports" and exited 0, whatever the G-code held
        code, out, _ = self.check({"Outer wall": 3000.0, "Support": 600.0, "Support interface": 123.0})
        self.assertEqual(code, 1)
        self.assertIn("error   plate 1: slice contains Support 600 s, Support interface 123 s (rule: no Support)", out)
        self.assertNotIn("no supports", out)

    def test_no_supports_is_said_only_when_looked_for(self):
        code, out, _ = self.check({"Outer wall": 3723.0})
        self.assertEqual(code, 0)
        self.assertIn("ok      plate 1: 1h02m03s, 12.00 g, no supports (time per feature from this tool's time model)", out)

    def test_a_rule_that_cant_be_checked_doesnt_pass(self):
        code, out, _ = self.check({})
        self.assertEqual(code, 1)
        self.assertIn("forbidden features can't be checked", out)


class Cache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.slices = root / "cache" / "slices"
        for name in ("a" * 24 + "-p1-02.08.02.61", "work-left"):
            (self.slices / name).mkdir(parents=True)
            (self.slices / name / "plate_1.gcode.gz").write_bytes(b"x" * 2000)
        self.patches = [mock.patch.object(slicing, "CACHE", root / "cache"),
                        mock.patch.dict(os.environ, {"SLICER_OPT_DATA": str(root / "data")})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def left(self):
        return sorted(p.name for p in self.slices.iterdir()) if self.slices.exists() else []

    def test_dry_run_removes_nothing_with_clear_either(self):
        # --clear was looked at first: `cache --clear --dry-run` cleared the cache
        from slicer_optimizer import server
        with mock.patch.object(server, "running_instance", return_value=None):
            code, out, _ = run("cache", "--clear", "--dry-run")
            self.assertEqual(code, 0)
            self.assertIn("--clear would remove 2 folders, 4 KB", out)
            self.assertEqual(len(self.left()), 2)
            code, out, _ = run("cache", "--clear")
        self.assertEqual((code, self.left()), (0, []))
        self.assertIn("Cache cleared: 2 folders, 4 KB", out)

    def test_clear_waits_for_the_app_to_quit(self):
        # its finished runs read their layers from these folders, and a slice in progress works in one
        from slicer_optimizer import server
        with mock.patch.object(server, "running_instance", return_value={"pid": 1, "port": 8765}):
            code, _, err = run("cache", "--clear")
            self.assertEqual(code, 2)
            self.assertIn("the app is running (port 8765)", err)
            self.assertEqual(len(self.left()), 2)
            self.assertEqual(run("cache", "--clear", "--dry-run")[0], 0)  # looking is fine


if __name__ == "__main__":
    unittest.main()
