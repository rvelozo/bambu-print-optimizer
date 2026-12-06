"""Runs and the Bambu Studio version that measured them; new metrics from a run's own slice.

No real slicing: a stub stands in for Bambu Studio. It writes cache folders the
way slice_bytes does (<sha>-p<plate>-<version>, result.json, meta.json), and
the old version slices every plate 16 s longer, as 02.08.04.57 did the v7 rails
against 02.08.02.61. Every change here does nothing, so any time difference
between a change and the current settings is the version's.
"""

import hashlib
import importlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from slicer_optimizer import slicing, optimize, paths
from slicer_optimizer.project3mf import Project, ProjectError

from .fixtures import make_project

OLD, NEW = "02.08.04.57", "02.08.02.61"
NOOP = [{"key": "bridge_speed", "value": "80", "object_id": None}]
ANALYSIS = {"flow": {"cap": None, "near_cap_s": 0.0}, "filament": {}, "quality": None, "layers": []}


class FakeBambu:
    """slice_bytes without Bambu Studio: the installed version (BAMBU_STUDIO_VERSION) sets the time."""

    def __init__(self, cache: Path):
        self.cache = cache
        self.calls: list[tuple[int, str]] = []

    def __call__(self, data, plate, repeats=1, **kw):
        version = paths.studio_version()
        self.calls.append((plate, version))
        folder = self.cache / f"{hashlib.sha256(data).hexdigest()[:24]}-p{plate}-{version}"
        folder.mkdir(parents=True, exist_ok=True)
        total = 5000.0 + plate + (16.0 if version == OLD else 0.0)
        entry = {"id": plate, "total_predication": total, "main_predication": total - 100,
                 "filaments": [{"id": 1, "total_used_g": 56.84}], "feature_type_times": {"Outer wall": total - 100}}
        (folder / "result.json").write_text(json.dumps({"sliced_plates": [entry]}))
        sample = {"total_s": total, "grams": 56.84, "feature_s": entry["feature_type_times"], "wall_s": 2.0}
        (folder / "meta.json").write_text(json.dumps({"sha256": hashlib.sha256(data).hexdigest(), "plate": plate,
                                                      "version": version, "created": time.time(),
                                                      "samples": [sample] * max(1, repeats)}))
        return slicing.load_result(folder, plate)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"SLICER_OPT_DATA": str(root / "data"), "BAMBU_STUDIO_VERSION": OLD})
        self.env.start()
        from slicer_optimizer import server
        self.server = importlib.reload(server)
        self.fake = FakeBambu(root / "cache")
        self.patches = [mock.patch.object(self.server.slicing, "slice_bytes", self.fake),
                        mock.patch.object(self.server.layers, "load_or_build", lambda folder, plate: ANALYSIS)]
        for p in self.patches:
            p.start()
        self.hub = self.server.Hub(start_worker=False)
        (root / "work").mkdir()
        self.file = make_project(root / "work" / "part.3mf")

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.env.stop()
        importlib.reload(self.server)
        self.tmp.cleanup()

    def work(self, app):
        """Run the queue the way the worker does: priority, then order; queued runs only."""
        jobs = []
        while not self.hub.worker.q.empty():
            jobs.append(self.hub.worker.q.get())
        done = []
        for priority, _, pid, run_id in sorted(jobs):
            run = app.runs.runs.get(run_id)
            if run is not None and run["status"] == "queued":
                app.process(run_id)
                done.append((priority, run_id))
        return done

    def baseline_ids(self, app):
        return sorted(r["id"] for r in app.runs.runs.values() if not r["changes"])


class VersionTest(Base):
    def test_runs_and_print_log_record_the_version(self):
        app = self.hub.open(self.file)
        self.work(app)
        trial = app.runs.add(1, NOOP, None, "trial")
        app.enqueue(trial["id"])
        self.work(app)
        self.assertEqual({r["bambu_studio"] for r in app.runs.runs.values()}, {OLD})
        self.assertEqual(app.run_view(trial)["bambu_studio"], OLD)
        entry = app.log_print({"run_id": trial["id"], "actual_s": "1h24m", "outcome": "ok"})
        self.assertEqual(entry["bambu_studio"], OLD)
        saved = json.loads((app.dir / "prints.json").read_text())["prints"][0]
        self.assertEqual(saved["bambu_studio"], OLD)

    def test_a_no_op_change_after_a_downgrade_is_no_change(self):
        # The owner's case: current settings sliced by 02.08.04.57, Bambu Studio downgraded to
        # 02.08.02.61, then a change that does nothing. Compared with the old baseline it measured
        # −16 s, above the 10 s threshold, and the optimizer counted it as helping.
        app = self.hub.open(self.file)
        self.work(app)
        old_base = dict(app.baseline(1))
        os.environ["BAMBU_STUDIO_VERSION"] = NEW
        app.load()
        trial = app.runs.add(1, NOOP, None, "trial")
        app.enqueue(trial["id"])
        order = self.work(app)
        self.assertEqual(order[-1][1], trial["id"])  # the re-sliced baselines go first
        base, trial = app.baseline(1), app.runs.runs[trial["id"]]
        self.assertEqual((base["bambu_studio"], trial["bambu_studio"]), (NEW, NEW))
        self.assertEqual(trial["metrics"]["total_s"] - old_base["metrics"]["total_s"], -16.0)  # what it read before
        self.assertEqual(trial["metrics"]["total_s"] - base["metrics"]["total_s"], 0.0)
        goals, base_goals = app.goals_of(trial, base), app.goals_of(base, base)
        effects = optimize.effects([{"key": "bridge_speed", "values": ["80"]}], {("bridge_speed", "80"): goals},
                                   base_goals, {"time_s": 3}, {"time_s": base["metrics"]["tolerance_s"]})
        self.assertEqual(effects[0]["values"][0]["helps"], [])

    def test_another_version_hides_runs_and_reslices_only_the_baselines(self):
        app = self.hub.open(self.file)
        self.work(app)
        trial = app.runs.add(1, NOOP, None, "trial")
        app.enqueue(trial["id"])
        self.work(app)
        os.environ["BAMBU_STUDIO_VERSION"] = NEW
        app.load()
        jobs = sorted(self.hub.worker.q.queue)
        self.assertEqual(sorted(j[3] for j in jobs), self.baseline_ids(app))  # the baselines and nothing else
        self.assertEqual({j[0] for j in jobs}, {0})
        self.assertEqual(sorted(r["id"] for r in app.runs.current()), self.baseline_ids(app))
        self.assertEqual({r["status"] for r in app.runs.current()}, {"queued"})
        note = app.runs_view()["other_version"]
        self.assertEqual((note["n"], note["versions"], note["installed"]), (1, [f"Bambu Studio {OLD}"], f"Bambu Studio {NEW}"))
        self.assertEqual(note["estimate_s"], 2)  # the slice took 2 s then (the stub's analysis takes ~0)
        # its numbers are never compared with this version's
        hidden = app.runs.runs[trial["id"]]
        self.assertIsNone(app.goals_of(hidden))
        with self.assertRaisesRegex(ProjectError, f"measured with Bambu Studio {OLD}"):
            app.save_run(hidden, str(Path(self.tmp.name) / "v.3mf"), overwrite=False)
        self.work(app)
        self.assertEqual(self.fake.calls[-2:], [(1, NEW), (2, NEW)])
        self.assertEqual(app.runs.other_version(), [hidden])
        # asking for the same change again measures it again; so does the note's button
        self.assertTrue(app.needs_slice(app.runs.add(1, NOOP, None, "trial")))
        self.assertEqual(app.remeasure(), 1)
        self.work(app)
        self.assertEqual(app.runs.runs[trial["id"]]["bambu_studio"], NEW)
        self.assertIsNone(app.runs_view()["other_version"])
        self.assertIn(trial["id"], [r["id"] for r in app.runs.current()])

    def test_a_change_of_version_while_the_app_runs(self):
        app = self.hub.open(self.file)
        self.work(app)
        os.environ["BAMBU_STUDIO_VERSION"] = NEW  # no reload: the next poll notices
        view = app.runs_view()
        self.assertEqual({r["status"] for r in view["runs"]}, {"queued"})
        self.assertEqual({r["goals"] for r in view["runs"]}, {None})  # the old numbers aren't shown meanwhile
        self.assertEqual(sorted(j[3] for j in self.hub.worker.q.queue), self.baseline_ids(app))

    def test_a_run_without_a_recorded_version_reads_its_folder(self):
        app = self.hub.open(self.file)
        self.work(app)
        for r in app.runs.runs.values():
            r.pop("bambu_studio")  # runs from before 2026-10-23
        self.assertEqual({self.server.studio_of(r) for r in app.runs.runs.values()}, {OLD})
        os.environ["BAMBU_STUDIO_VERSION"] = NEW
        app.load()
        self.assertEqual({r["status"] for r in app.runs.current()}, {"queued"})

    def test_searches_and_optimizations_leave_other_versions_out(self):
        app = self.hub.open(self.file)
        self.work(app)
        s = app.searches.create(1, "sensitivity", [{"key": "bridge_speed", "values": ["60", "80"]}])
        self.work(app)
        self.assertEqual(app.searches.view(app.searches.items[s["id"]])["counts"]["done"], 3)  # with the current value
        os.environ["BAMBU_STUDIO_VERSION"] = NEW
        app.load()
        self.work(app)  # the baselines
        view = app.searches.view(app.searches.items[s["id"]])
        self.assertEqual((view["counts"]["done"], view["counts"]["other_version"]), (1, 2))  # the baseline is re-sliced
        self.assertEqual(sum(c["goals"] is None for c in view["candidates"]), 2)
        item = {"plate": 1, "searches": {"measure": s["id"]}, "weights": {"time_s": 3},
                "knobs": [{"key": "bridge_speed", "values": ["60", "80"]}]}
        data = app.optimizations._data(item)
        self.assertEqual(data["counts"]["other_version"], 2)
        self.assertEqual([p["run_id"] for p in data["points"]], [app.baseline(1)["id"]])
        self.assertFalse(any(r["measured"] for e in data["effects"] for r in e["values"]))
        # an unfinished optimization measures its own candidates again: one version for every number
        self.assertEqual(app.searches.remeasure(s["id"]), 2)
        self.work(app)
        self.assertEqual(app.searches.view(app.searches.items[s["id"]])["counts"]["done"], 3)


class MetricsFromTheCache(Base):
    """After an update changes how metrics are computed, stored runs get new metrics from their own
    slice: no building, no slicing (the owner's v7 runs: 329 of 334 were re-sliced, 1-2 h)."""

    def stale_metrics(self, app):
        for r in app.runs.runs.values():
            r["metrics"]["v"] = self.server.METRICS_VERSION - 1
        app.runs.save()

    def test_new_metrics_come_from_the_runs_own_slice(self):
        app = self.hub.open(self.file)
        self.work(app)
        trial = app.runs.add(1, NOOP, None, "trial")
        app.enqueue(trial["id"])
        self.work(app)
        folders = {r["id"]: r["folder"] for r in app.runs.runs.values()}
        self.stale_metrics(app)
        calls = len(self.fake.calls)
        with mock.patch.object(Project, "build", side_effect=AssertionError("built")):
            app.load()
            self.assertEqual({j[0] for j in self.hub.worker.q.queue}, {2})  # after your new trials
            self.assertEqual(len(self.work(app)), 3)
        self.assertEqual(len(self.fake.calls), calls)  # nothing sliced
        for r in app.runs.runs.values():
            self.assertEqual((r["status"], r["metrics"]["v"], r["folder"]), ("done", self.server.METRICS_VERSION, folders[r["id"]]))
            self.assertEqual(r["metrics"]["total_s"], 5017.0 if r["plate"] == 1 else 5018.0)

    def test_metrics_say_which_presets_a_re_base_couldnt_load(self):
        # from a fresh slice, and again when the metrics are recomputed from the run's own folder
        missing = ["filament 2 Some PLA"]
        fake = self.fake

        def slice_bytes(data, plate, repeats=1, **kw):
            res = fake(data, plate, repeats, **kw)
            res.rebase_missing = list(missing)
            return res

        load_result = self.server.slicing.load_result

        def own_slice(folder, plate):
            res = load_result(folder, plate)
            res.rebase_missing = list(missing)
            return res

        with mock.patch.object(self.server.slicing, "slice_bytes", slice_bytes):
            app = self.hub.open(self.file)
            self.work(app)
        self.assertEqual({tuple(r["metrics"]["rebase_missing"]) for r in app.runs.runs.values()}, {tuple(missing)})
        self.stale_metrics(app)
        for r in app.runs.runs.values():
            r["metrics"].pop("rebase_missing")
        with mock.patch.object(self.server.slicing, "load_result", own_slice), \
                mock.patch.object(self.server.slicing, "slice_bytes", side_effect=AssertionError("sliced")):
            app.load()
            self.work(app)
        for r in app.runs.runs.values():
            self.assertEqual((r["metrics"]["v"], r["metrics"]["rebase_missing"]), (self.server.METRICS_VERSION, missing))

    def test_a_slice_the_cache_lost_is_sliced_again(self):
        app = self.hub.open(self.file)
        self.work(app)
        base = app.baseline(1)
        for f in Path(base["folder"]).iterdir():
            f.unlink()
        calls = len(self.fake.calls)
        app.load()
        self.work(app)
        self.assertEqual(self.fake.calls[calls:], [(1, OLD)])

    def test_runs_of_another_version_are_not_recomputed(self):
        app = self.hub.open(self.file)
        self.work(app)
        trial = app.runs.add(1, NOOP, None, "trial")
        app.enqueue(trial["id"])
        self.work(app)
        self.stale_metrics(app)
        os.environ["BAMBU_STUDIO_VERSION"] = NEW
        app.load()
        self.assertNotIn(trial["id"], [j[3] for j in self.hub.worker.q.queue])
        self.work(app)
        self.assertEqual(app.runs.runs[trial["id"]]["metrics"]["v"], self.server.METRICS_VERSION - 1)


if __name__ == "__main__":
    unittest.main()
