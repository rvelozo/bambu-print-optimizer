"""`slicer-opt cache`: size per Bambu Studio version, what runs use, and pruning.

A made-up cache: folders named the way slice_bytes names them, with a meta.json
whose "created" sets their age, and a data folder whose runs point at some.
"""

import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from slicer_optimizer import slicing, cli

NOW, OLD = "02.08.02.61", "02.08.04.57"
DAY = 86400


class CacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.slices = root / "cache" / "slices"
        self.slices.mkdir(parents=True)
        self.patches = [mock.patch.object(slicing, "CACHE", root / "cache"),
                        mock.patch.dict(os.environ, {"BAMBU_STUDIO_VERSION": NOW})]
        for p in self.patches:
            p.start()
        now = time.time()
        self.made = {}
        for name, version, age_days, size in [
            ("a" * 24 + "-p1-" + OLD, OLD, 40, 3000),   # used by a run, but another version
            ("b" * 24 + "-p1-" + OLD, OLD, 1, 1000),    # unused, another version
            ("c" * 24 + "-p1-" + NOW, NOW, 40, 2000),   # used by a run
            ("d" * 24 + "-p2-" + NOW, NOW, 40, 500),    # unused and old
            ("e" * 24 + "-p2-" + NOW, NOW, 2, 700),     # unused, recent
        ]:
            d = self.slices / name
            d.mkdir()
            (d / "plate.gcode.gz").write_bytes(b"x" * size)
            (d / "meta.json").write_text(json.dumps({"version": version, "created": now - age_days * DAY}))
            self.made[name] = d
        for name, age_s in (("work-old", 7200), ("work-new", 60)):  # a stopped slice; one still slicing
            d = self.slices / name
            d.mkdir()
            (d / "input.3mf").write_bytes(b"y" * 100)
            os.utime(d, (now - age_s, now - age_s))
        data = root / "data" / "projects" / "0123456789abcdef"
        data.mkdir(parents=True)
        runs = [{"id": "r1", "folder": str(self.made["a" * 24 + "-p1-" + OLD])},
                {"id": "r2", "folder": str(self.made["c" * 24 + "-p1-" + NOW])}, {"id": "r3"}]
        (data / "runs.json").write_text(json.dumps({"runs": runs}))
        from slicer_optimizer import server
        self.patches.append(mock.patch.object(server, "DATA", root / "data"))
        self.patches[-1].start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["cache", *args])
        return code, out.getvalue(), err.getvalue()

    def left(self):
        return sorted(d.name for d in self.slices.iterdir())

    def test_what_prune_removes(self):
        from slicer_optimizer.server import referenced_slices
        plan = slicing.prune_plan(slicing.cache_entries(), referenced_slices(), NOW, days=30)
        got = {e["name"]: why for e, why in plan}
        self.assertEqual(got, {"a" * 24 + "-p1-" + OLD: f"Bambu Studio {OLD}", "b" * 24 + "-p1-" + OLD: f"Bambu Studio {OLD}",
                               "d" * 24 + "-p2-" + NOW: "no run uses it", "work-old": "left by a stopped slice"})
        # with no Bambu Studio to tell which version is current, versions are left alone
        plan = slicing.prune_plan(slicing.cache_entries(), referenced_slices(), None, days=30)
        self.assertEqual({e["name"] for e, _ in plan}, {"d" * 24 + "-p2-" + NOW, "work-old"})

    def test_report_per_version(self):
        code, out, _ = self.run_cli()
        self.assertEqual(code, 0)
        rows = {v: line for line in out.splitlines()[2:] for v in (NOW, OLD) if f"Bambu Studio {v}" in line}
        self.assertIn("(installed)", rows[NOW])
        self.assertRegex(rows[NOW], r"3 .*1, 2 KB .*2, 1 KB")    # 3 slices: 1 used (2000 B), 2 not (1200 B)
        self.assertRegex(rows[OLD], r"2 .*1, 3 KB .*1, 1 KB")
        self.assertIn("Work folders of stopped slices: 2", out)
        self.assertLess(out.index(NOW), out.index(OLD))  # the installed version first

    def test_dry_run_then_prune(self):
        with mock.patch.object(cli, "_stale_app", return_value=None):
            code, out, _ = self.run_cli("--dry-run")
            self.assertEqual(code, 0)
            self.assertIn("--prune would remove 4 folders", out)
            self.assertEqual(len(self.left()), 7)  # nothing removed
            code, out, _ = self.run_cli("--prune")
        self.assertEqual(code, 0)
        self.assertIn("Removed 4 folders, 5 KB", out)
        self.assertIn(f"2 Bambu Studio {OLD} (4 KB)", out)
        self.assertEqual(self.left(), ["c" * 24 + "-p1-" + NOW, "e" * 24 + "-p2-" + NOW, "work-new"])

    def test_prune_waits_for_an_older_app_to_quit(self):
        # Code from before this change still lists runs of other versions and would slice them again
        from slicer_optimizer import launcher, server
        with mock.patch.object(server, "running_instance", return_value={"pid": 1, "port": 1}), \
                mock.patch.object(launcher, "health", return_value={"app": "slicer-optimizer", "version": "0.1.0"}):
            code, _, err = self.run_cli("--prune")
        self.assertEqual(code, 2)
        self.assertIn("quit it first", err)
        self.assertEqual(len(self.left()), 7)


if __name__ == "__main__":
    unittest.main()
