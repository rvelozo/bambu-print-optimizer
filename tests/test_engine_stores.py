"""Measuring plans, optimizations and searches as they run in the app, with a stub for the slicer.

No slicing: the stub writes cache folders the way slice_bytes does, with numbers worked out from
the settings of the file it's given, so every stage can be walked through by hand (work() does
what the worker does, tick() what the hub's thread does every 2 s).
"""

import hashlib
import importlib
import io
import json
import os
import re
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from slicer_optimizer import optimize, paint, slicing, testplate
from slicer_optimizer.project3mf import ProjectError

from .fixtures import PRINT_SETTINGS, U1_SETTINGS, make_project
from .test_hub import rewrite_setting

DEPTH = "mmu_segmented_region_max_width"


def meta(ms: str, key: str) -> list[str]:
    return re.findall(r'<metadata key="%s" value="([^"]*)"' % re.escape(key), ms)


def column(ps, ms):
    """A color column: thinner skins and less priming save plastic and time."""
    depth = float((meta(ms, DEPTH) or [ps.get(DEPTH) or 0])[0])
    prime = ps["prime_volume"]
    tower = float(prime[0] if isinstance(prime, list) else prime) * 0.4
    part = {0: 80.0, 1: 50.0, 2: 60.0, 3: 70.0}[depth] - (5.0 if meta(ms, "extruder")[0] != "4" else 0.0)
    return {"total_s": 6000 + 40 * part + 20 * tower, "grams": part + tower, "tower_g": tower}


def lid(ps, ms):
    """A plain part: bridge speed and top shells really help."""
    bridge = float((meta(ms, "bridge_speed") or ps["bridge_speed"])[0].split(",")[0])
    top = int((meta(ms, "top_shell_layers") or [ps["top_shell_layers"]])[0])
    return {"total_s": 5000 + (50 - bridge) * 4 + (top - 5) * 100, "grams": 50 + (top - 5) * 2}


class Stub:
    def __init__(self, cache: Path, model):
        self.cache, self.model, self.fail = cache, model, lambda ps, ms: False

    def __call__(self, data, plate, repeats=1, slicer=None, **kw):
        tag = slicer.tag()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            ps, ms = json.loads(z.read("Metadata/project_settings.config")), z.read("Metadata/model_settings.config").decode()
        if self.fail(ps, ms):
            raise slicing.SliceError("the slicer crashed")
        out = self.model(ps, ms)
        sha = hashlib.sha256(data).hexdigest()
        folder = self.cache / f"{sha[:24]}-p{plate}-{tag}"
        folder.mkdir(parents=True, exist_ok=True)
        feature_s = {k: 60.0 for k in ("Outer wall", "Sparse infill", "Top surface", "Bridge", "Internal solid infill", "Bottom surface")}
        measured = {"source": "gcode", "total_s": out["total_s"], "model_s": out["total_s"], "grams": out["grams"],
                    "filament_g": {"1": out["grams"]}, "feature_s": feature_s, "objects": [], "warning": "", "tool_changes": 80, "layers": 80}
        sample = {"total_s": out["total_s"], "grams": out["grams"], "feature_s": feature_s, "wall_s": 2.0}
        (folder / "meta.json").write_text(json.dumps({"sha256": sha, "plate": plate, "version": tag, "created": time.time(),
                                                      "measured": measured, "samples": [sample] * max(1, repeats)}))
        (folder / "analysis.json").write_text(json.dumps({
            "flow": {"cap": None, "near_cap_s": 0.0}, "filament": {}, "quality": None, "layers": [],
            "filaments": {"tower_g": out.get("tower_g", 0.0), "support_g": 0.0, "part_g": out["grams"], "tool_changes": 80}}))
        return slicing.load_result(folder, plate)


class Base(unittest.TestCase):
    MODEL = staticmethod(column)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "work").mkdir()
        self.env = mock.patch.dict(os.environ, {"SLICER_OPT_DATA": str(self.root / "data"), "BAMBU_STUDIO_VERSION": "02.08.02.61",
                                                "SNAPMAKER_ORCA_VERSION": "2.4.2"})
        self.env.start()
        self.stub = Stub(self.root / "cache", self.MODEL)
        from slicer_optimizer import layers
        self.patches = [mock.patch.object(slicing, "CACHE", self.root / "cache"),
                        mock.patch.object(slicing, "builtin_defaults", lambda slicer=None: {}),   # never the slicer's command line
                        mock.patch.object(slicing, "slice_bytes", self.stub),
                        mock.patch.object(layers, "load_or_build",
                                          lambda folder, plate: json.loads((Path(folder) / "analysis.json").read_text()))]
        for p in self.patches:
            p.start()
        self.start()

    def start(self):
        """A start of the app on the same data folder (again: a restart)."""
        from slicer_optimizer import server
        self.server = importlib.reload(server)
        self.hub = self.server.Hub(start_worker=False)
        return self.hub

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.env.stop()
        importlib.reload(self.server)
        self.tmp.cleanup()

    def work(self, app, limit=None):
        jobs = []
        while not self.hub.worker.q.empty():
            jobs.append(self.hub.worker.q.get())
        done = 0
        for job in sorted(jobs):
            run = app.runs.runs.get(job[3])
            if limit is not None and done >= limit:
                self.hub.worker.q.put(job)
            elif run is not None and run["status"] == "queued":
                try:
                    app.process(job[3])
                except Exception as e:  # what Worker.run does with a failed slice
                    app.runs.update(job[3], status="error", error=f"{type(e).__name__}: {e}")
                done += 1

    def call(self, app, method, route, body=None, qs=None):
        out = {}

        class H:
            hub = self.hub

            def _json(self, obj, code=200):
                out.update(json=obj, code=code)

            def _error(self, code, message):
                out.update(json={"error": message}, code=code)

            def _body(self):
                return body or {}

        app.extensions[f"{method} {route[0]}"](H(), route, qs or {})
        return out


class ColorPlan(Base):
    """A painted column (core 4, colors 1 and 2) whose depth is the object's own setting."""

    def open(self):
        self.file = self.root / "work" / "column.3mf"
        if not self.file.exists():
            settings = dict(U1_SETTINGS, printable_area=["0x0", "270x0", "270x270", "0x270"])
            self.file.write_bytes(testplate.make(json.dumps(settings).encode(), "Snapmaker_Orca-2.4.2", 4, [1, 2], [0]).data)
        app = self.hub.open(str(self.file))
        return app

    def paint(self, app):
        t0 = time.time()
        while app.paint.get(1)["status"] == "reading" and time.time() - t0 < 10:
            time.sleep(0.01)
        return app.paint.get(1)

    def record(self, app, depth=2, prime=30):
        ctx = app.colorplans.context(1)
        ids, printer = ctx["filament_ids"], ctx["printer"]
        for s in (1, 2):
            self.hub.calibrations.add("color_depth", printer, ids[s], depth, "good", ids[4])
        for s in (1, 2, 4):
            self.hub.calibrations.add("prime_volume", printer, ids[s], prime, "good")
        return ids, printer

    def ready(self):
        app = self.open()
        self.paint(app)
        self.work(app)
        return app

    def run_plan(self, app, rounds=4):
        plan = app.colorplans.create(1, [])
        for _ in range(rounds):
            self.work(app)
            app.colorplans.tick()
        return app.colorplans.items[plan["id"]]

    def rec(self, app, item):
        r = app.colorplans.view(item)["recommendation"]
        return r and sorted((c["key"], c["value"]) for c in r["changes"])

    BEST = [(DEPTH, "2"), ("prime_volume", "30")]

    def test_recommends_what_the_tests_allow(self):
        app = self.ready()
        self.record(app)
        item = self.run_plan(app)
        self.assertEqual((item["stage"], self.rec(app, item)), ("done", self.BEST))

    def test_a_restart_while_measuring_waits_for_the_paint(self):
        app = self.ready()
        self.record(app)
        pid = app.colorplans.create(1, [])["id"]
        self.work(app, limit=3)
        self.start().resume_pending()                    # the app starts again; nobody opens the page
        app = next(iter(self.hub.apps.values()))
        item = app.colorplans.items[pid]
        self.work(app)
        app.colorplans.tick()                            # the first to ask for the paint: it's still being read
        self.assertEqual(item["stage"], "measure")       # so nothing is chosen yet (it used to choose "nothing proven")
        self.paint(app)
        for _ in range(3):
            app.colorplans.tick()
            self.work(app)
        self.assertEqual((item["stage"], self.rec(app, item)), ("done", self.BEST))

    def test_a_result_recorded_while_the_project_was_closed(self):
        app = self.ready()
        ids, printer = self.record(app)
        pid = self.run_plan(app)["id"]
        self.start()
        self.hub.calibrations.add("prime_volume", printer, ids[1], 20, "good")   # from another project's page
        app = self.open()
        app.colorplans.tick()                            # before the page asked for the paint
        item = app.colorplans.items[pid]
        self.assertEqual(self.rec(app, item), self.BEST)
        self.paint(app)
        app.colorplans.tick()
        self.assertEqual((item["stage"], self.rec(app, item)), ("done", self.BEST))

    def test_no_choice_while_the_current_settings_are_sliced_again(self):
        app = self.ready()
        ids, printer = self.record(app)
        item = self.run_plan(app)
        app.enqueue(app.baseline(1)["id"], 0)
        self.hub.calibrations.add("prime_volume", printer, ids[1], 20, "good")
        app.colorplans.tick()
        self.assertEqual(item["combine"]["proven"] is not None, True)   # it used to become None here, for good
        for _ in range(3):
            self.work(app)
            app.colorplans.tick()
        self.assertEqual((item["stage"], self.rec(app, item)), ("done", self.BEST))

    def test_a_failed_slice_tried_again_changes_the_choice(self):
        app = self.ready()
        self.record(app)
        self.stub.fail = lambda ps, ms: meta(ms, DEPTH) == ["2"]
        item = self.run_plan(app)
        self.assertEqual(self.rec(app, item), [(DEPTH, "3"), ("prime_volume", "30")])
        self.stub.fail = lambda ps, ms: False
        failed = next(c["run_id"] for c in item["candidates"] if c["key"] == DEPTH and c["value"] == "2")
        app.enqueue(failed)                              # Retry on the run
        for _ in range(4):
            self.work(app)
            app.colorplans.tick()
        self.assertEqual((item["stage"], self.rec(app, item)), ("done", self.BEST))

    def test_a_recorded_result_changes_a_done_plan(self):
        app = self.ready()
        item = self.run_plan(app)
        self.assertIsNone(self.rec(app, item))           # nothing recorded, nothing recommended
        self.record(app)
        for _ in range(3):
            app.colorplans.tick()
            self.work(app)
        self.assertEqual((item["stage"], self.rec(app, item)), ("done", self.BEST))

    def test_a_slicer_update_midway_measures_its_runs_again(self):
        app = self.ready()
        self.record(app)
        pid = app.colorplans.create(1, [])["id"]
        item = app.colorplans.items[pid]
        self.work(app, limit=3)
        os.environ["SNAPMAKER_ORCA_VERSION"] = "2.4.3"
        for _ in range(6):
            app.sync_version()
            app.colorplans.tick()
            self.work(app)
        view = app.colorplans.view(item)
        self.assertEqual([e["measured"] for e in view["effects"]], [True] * len(view["effects"]))
        self.assertEqual(app.runs.other_version(), [])
        self.assertEqual((item["stage"], self.rec(app, item)), ("done", self.BEST))

    def test_stop_while_the_candidates_are_being_queued(self):
        app = self.open()
        self.paint(app)
        pid = app.colorplans.create(1, [])["id"]
        item = app.colorplans.items[pid]
        self.work(app)
        queue, n = app.colorplans._queue, []

        def queue_and_stop(it, changes):
            n.append(1)
            if len(n) == 3:
                app.colorplans.stop(pid)
            return queue(it, changes)
        with mock.patch.object(app.colorplans, "_queue", queue_and_stop):
            app.colorplans.tick()
        statuses = {r["status"] for r in app.runs.runs.values() if r["changes"]}
        self.assertEqual((item["stopped"], statuses), (True, {"cancelled"}))    # 7 were left queued under "Stopped"
        app.colorplans.resume(pid)
        self.assertEqual({r["status"] for r in app.runs.runs.values() if r["changes"]}, {"queued"})

    def test_stop_from_another_thread_waits_for_the_tick(self):
        app = self.ready()
        store = app.colorplans
        with store.ticking:
            t = threading.Thread(target=store.tick)
            t.start()
            t.join(0.2)
            self.assertTrue(t.is_alive())                # one stage change at a time
        t.join(5)
        self.assertFalse(t.is_alive())

    def test_runs_another_search_waits_for_stay_queued(self):
        app = self.ready()
        pid = app.colorplans.create(1, [])["id"]
        item = app.colorplans.items[pid]
        shared = next(c["run_id"] for c in item["candidates"] if c["key"] == "prime_volume" and c["value"] == "30")
        s = app.searches.create(1, "sensitivity", [{"key": "prime_volume", "values": ["30"]}])
        self.assertIn(shared, [c["run_id"] for c in s["candidates"]])
        app.searches.remove(s["id"])                     # the Designer's search is deleted
        self.assertEqual(app.runs.runs[shared]["status"], "queued")       # the plan still waits for it
        s = app.searches.create(1, "sensitivity", [{"key": "prime_volume", "values": ["30"]}])
        app.colorplans.stop(pid)                         # and the other way round
        self.assertEqual(app.runs.runs[shared]["status"], "queued")
        others = {app.runs.runs[c["run_id"]]["status"] for c in item["candidates"] if c["run_id"] != shared}
        self.assertEqual(others, {"cancelled"})
        app.searches.cancel(s["id"])
        self.assertEqual(app.runs.runs[shared]["status"], "cancelled")    # nothing waits for it any more
        pinned = app.runs.add(1, [{"key": "prime_volume", "value": "20", "object_id": None}], None, "search")
        app.runs.update(pinned["id"], pinned=True, status="queued")
        app.colorplans.resume(pid)
        app.colorplans.delete(pid)
        self.assertEqual(app.runs.runs[pinned["id"]]["status"], "queued")  # a run someone asked for by hand

    def test_messages_when_there_is_nothing_to_wait_for(self):
        app = self.open()
        self.paint(app)
        store = app.colorplans
        self.assertEqual(store.preview(1, set())["waiting"], app.project.slicer.installed())
        self.stub.fail = lambda ps, ms: True
        pid = store.create(1, [])["id"]
        self.work(app)
        p = store.preview(1, set())
        self.assertEqual((p["ready"], p["waiting"]), (False, False))
        self.assertIn("couldn't be sliced: SliceError: the slicer crashed", p["message"])
        store.tick()
        self.assertIn("couldn't be sliced", store.items[pid]["error"])
        base = app.baseline(1)
        app.runs.update(base["id"], status="cancelled")
        self.assertIn("was stopped", store.preview(1, set())["message"])

    def test_paint_that_cant_be_read_ends_the_wait(self):
        with mock.patch.object(paint, "examine", side_effect=paint.PaintError("no triangles on plate 1")):
            app = self.open()
            self.assertEqual(self.paint(app)["status"], "error")
        self.work(app)
        store = app.colorplans
        p = store.preview(1, set())
        self.assertEqual((p["ready"], p["waiting"]), (False, False))
        self.assertIn("paint couldn't be read: no triangles", p["message"])   # it said "Reading the model's paint." forever
        item = store.items[store.create(1, [])["id"]]
        self.assertIn("paint couldn't be read", item["error"])              # and a plan waited in "baseline" forever

    def test_one_plans_trouble_is_its_own(self):
        app = self.ready()
        store = app.colorplans
        pid = store.create(1, [])["id"]
        with mock.patch.object(store, "_advance", side_effect=KeyError(5)), mock.patch("traceback.print_exc"):
            store.tick()                                 # must not raise: the hub ticks the optimizations in the same breath
        self.assertIn("KeyError", store.items[pid]["error"])
        store.tick()

    def test_a_plan_of_an_earlier_version_of_the_file_is_refused_by_id(self):
        app = self.ready()
        pid = self.run_plan(app)["id"]
        settings = dict(U1_SETTINGS, printable_area=["0x0", "270x0", "270x270", "0x270"], prime_volume="40")
        self.file.write_bytes(testplate.make(json.dumps(settings).encode(), "Snapmaker_Orca-2.4.2", 4, [1, 2], [0]).data)
        app.load()
        for action in ("stop", "resume"):
            with self.assertRaises(ProjectError):
                self.call(app, "POST", ["colors", pid, action])
        self.assertEqual(self.call(app, "DELETE", ["colors", pid])["json"], {"deleted": pid})

    def test_records_the_page_cant_use_are_refused(self):
        app = self.ready()
        base = {"plate": 1, "kind": "prime_volume", "surface": 1, "verdict": "good"}
        for value in ("nan", "inf", "-1", None, "10"):   # 10 is below the filament's minimal purge of 15: 15 is what printed
            with self.assertRaises(ValueError, msg=value):
                self.call(app, "POST", ["calibration"], {**base, "value": value})
        with self.assertRaises(ValueError):              # a depth is about a color over another filament
            self.call(app, "POST", ["calibration"], {**base, "kind": "color_depth", "value": "2"})
        self.call(app, "POST", ["calibration"], {**base, "value": "15"})
        view = self.call(app, "GET", ["calibration"], qs={"plate": "1"})["json"]
        json.dumps(view, allow_nan=False)
        self.assertEqual(view["prime_floors"]["1"], 15.0)
        self.assertEqual(view["pair_floors"], [{"surface": 1, "base": 4, "floor": None}, {"surface": 2, "base": 4, "floor": None}])

    def test_the_test_plate_never_replaces_the_project(self):
        app = self.ready()
        before = self.file.read_bytes()
        for dest in (self.file, str(self.file).upper() if os.path.exists(str(self.file).upper()) else self.file):
            with self.assertRaises(ProjectError):
                self.call(app, "POST", ["testplate"], {"plate": 1, "depths": [0, 2], "path": str(dest), "overwrite": True})
        with mock.patch.object(self.server, "choose_save_path", lambda *a: str(self.file)), \
                self.assertRaises(ProjectError):         # a Save dialog that answered "replace" is no permission either
            self.call(app, "POST", ["testplate"], {"plate": 1, "depths": [0, 2], "dialog": True})
        self.assertEqual(self.file.read_bytes(), before)
        out = self.call(app, "POST", ["testplate"], {"plate": 1, "depths": [0, 2], "path": str(self.root / "work" / "t.3mf")})["json"]
        self.assertEqual(out["plate"]["notes"], [])


class Optimize(Base):
    MODEL = staticmethod(lid)

    def ready(self):
        self.file = make_project(self.root / "work" / "part.3mf")
        app = self.hub.open(str(self.file))
        self.work(app)
        return app

    def test_deleting_one_optimization_leaves_the_others_runs(self):
        app = self.ready()
        st = app.optimizations
        a = st.create(1, {"time_s": 3}, {}, None, None)
        b = st.create(1, {"time_s": 3, "grams": 1}, {}, None, None)
        sa = st.items[a["id"]]["searches"]["measure"]
        st.delete(a["id"])
        self.assertNotIn(sa, app.searches.items)         # its search goes with it
        for _ in range(4):
            st.tick()
            self.work(app)
        v = st.view(st.items[b["id"]])
        measured = [r["measured"] for e in v["effects"] for r in e["values"]]
        self.assertEqual((v["stage"], measured), ("done", [True] * 7))     # it used to end "done" with 0 of 7 measured
        self.assertEqual(sorted(c["key"] for c in v["pick"]["changes"]), ["bridge_speed", "top_shell_layers"])

    def test_stop_cancels_what_only_it_waits_for(self):
        app = self.ready()
        st = app.optimizations
        a = st.create(1, {"time_s": 3}, {}, None, None)
        st.stop(a["id"])
        statuses = {r["status"] for r in app.runs.runs.values() if r["changes"]}
        self.assertEqual(statuses, {"cancelled"})
        st.resume(a["id"])
        self.assertEqual({r["status"] for r in app.runs.runs.values() if r["changes"]}, {"queued"})

    def test_a_bad_request_stores_nothing(self):
        app = self.ready()
        for body in ({"limits": {"max_time_s": "2h"}}, {"limits": ["x"]}, {"allowed": 5}, {"budget_s": "soon"}, {"weights": {"time_s": "x"}}):
            with self.assertRaises(ProjectError, msg=body):
                self.call(app, "POST", ["optimize"], {"plate": 1, "weights": {"time_s": 3}, **body})
        self.assertEqual(app.optimizations.items, {})
        self.assertEqual(self.call(app, "GET", ["optimize"], qs={"plate": "1"})["json"]["optimizations"], [])
        o = self.call(app, "POST", ["optimize"], {"plate": 1, "weights": {"time_s": 3}, "limits": {"max_grams": None}})["json"]
        with self.assertRaises(ProjectError):
            self.call(app, "POST", ["optimize", o["id"], "priorities"], {"limits": {"max_grams": "light"}})
        self.assertEqual(app.optimizations.items[o["id"]]["limits"], {})

    def test_one_optimizations_trouble_is_its_own(self):
        app = self.ready()
        st = app.optimizations
        o = st.create(1, {"time_s": 3}, {}, None, None)
        with mock.patch.object(st, "_advance", side_effect=TypeError("boom")), mock.patch("traceback.print_exc"):
            st.tick()
        item = st.items[o["id"]]
        self.assertEqual(item["stage"], "done")
        self.assertIn("TypeError: boom", item["error"])

    def test_two_ticks_make_one_search(self):
        app = self.ready()
        st = app.optimizations
        item = {"id": "race000001", "plate": 1, "created": time.time(), "weights": optimize.clean_weights({"time_s": 3}),
                "limits": {}, "allowed": None, "budget_s": None, "stage": "baseline", "searches": {}, "skipped": [], "notes": [],
                "source_sha": app.runs.source_sha}
        st.items[item["id"]] = item
        gate, real = threading.Barrier(2, timeout=0.5), optimize.choose_knobs

        def slow(*a, **k):                               # both ticks past the stage check before either goes on
            try:
                gate.wait()
            except threading.BrokenBarrierError:
                pass
            return real(*a, **k)
        with mock.patch.object(optimize, "choose_knobs", slow):
            ticks = [threading.Thread(target=st.tick) for _ in range(2)]
            for t in ticks:
                t.start()
            for t in ticks:
                t.join()
        self.assertEqual(len([s for s in app.searches.items.values() if s.get("by") == item["id"]]), 1)

    def test_a_pick_inside_the_noise_is_the_current_settings(self):
        self.stub.model = lambda ps, ms: {"total_s": lid(ps, ms)["total_s"] / 1000 + 4995, "grams": 50.0}   # every change: under 1 s
        app = self.ready()
        st = app.optimizations
        o = st.create(1, {"time_s": 3}, {"strength_pct": 90}, None, None)
        for _ in range(4):
            self.work(app)
            st.tick()
        v = st.view(st.items[o["id"]])
        self.assertEqual((v["stage"], [e["matters"] for e in v["effects"]]), ("done", [False] * len(v["effects"])))
        self.assertEqual(v["pick"]["changes"], [])       # it used to recommend a change worth less than the threshold
        self.assertIn("strength limit wasn't applied", " ".join(v["notes"]))   # no layers in the stub: no strength to keep

    def test_an_earlier_versions_optimization_is_refused_by_id(self):
        app = self.ready()
        st = app.optimizations
        o = st.create(1, {"time_s": 3}, {}, None, None)
        rewrite_setting(self.file, "top_shell_layers", "9")
        app.load()
        self.assertEqual(self.call(app, "GET", ["optimize", o["id"]])["code"], 404)
        self.assertEqual(self.call(app, "POST", ["optimize", o["id"], "priorities"], {"weights": {"time_s": 1}})["code"], 404)
        self.assertEqual(self.call(app, "DELETE", ["optimize", o["id"]])["json"], {"deleted": o["id"]})

    def test_preview_says_why_it_isnt_ready(self):
        self.stub.fail = lambda ps, ms: True
        app = self.ready()
        p = app.optimizations.preview(1, optimize.clean_weights({"time_s": 3}), None, None)
        self.assertEqual((p["ready"], p["waiting"]), (False, False))
        self.assertIn("couldn't be sliced: SliceError", p["message"])
        o = app.optimizations.create(1, {"time_s": 3}, {}, None, None)
        self.assertIn("couldn't be sliced: SliceError", app.optimizations.items[o["id"]]["error"])


class Designer(Base):
    MODEL = staticmethod(lid)

    def test_too_many_combinations_are_counted_not_built(self):
        app = self.hub.open(str(make_project(self.root / "work" / "part.3mf")))
        knobs = [{"key": k, "values": [str(v) for v in range(100)]} for k in ("bridge_speed", "top_shell_layers", "sparse_infill_density")] * 4
        t0 = time.time()
        with self.assertRaises(ProjectError) as e:       # 10^24 of them: built first, this never came back
            app.searches.create(1, "grid", knobs)
        self.assertLess(time.time() - t0, 1.0)
        self.assertIn("too many", str(e.exception))
        for bad in ("bridge_speed", [{"key": "bridge_speed", "values": "100"}], [{"values": ["1"]}], [5]):
            with self.assertRaises(ProjectError, msg=bad):
                app.searches.create(1, "grid", bad)
        self.assertEqual(app.searches.items, {})

    def test_an_earlier_versions_search_is_refused_by_id(self):
        file = make_project(self.root / "work" / "part.3mf")
        app = self.hub.open(str(file))
        s = app.searches.create(1, "sensitivity", [{"key": "bridge_speed", "values": ["100"]}])
        self.assertEqual(self.call(app, "GET", ["searches", s["id"]])["code"], 200)
        rewrite_setting(file, "top_shell_layers", "9")
        app.load()
        self.assertEqual(self.call(app, "GET", ["searches", s["id"]])["code"], 404)
        self.assertEqual(self.call(app, "POST", ["searches", s["id"], "resume"])["code"], 404)

    def test_damaged_stores_are_set_aside_and_the_project_opens(self):
        file = make_project(self.root / "work" / "part.3mf")
        folder = self.hub.open(str(file)).dir
        texts = {"optimizations.json": "{", "searches.json": "", "colorplans.json": "[]"}
        for name, text in texts.items():
            (folder / name).write_text(text)
        self.start()
        app = self.hub.open(str(file))                   # used to fail with a JSON error
        self.assertEqual((app.optimizations.items, app.searches.items, app.colorplans.items), ({}, {}, {}))
        for name, text in texts.items():
            self.assertEqual([f.read_text() for f in folder.glob(name + ".bad-*")], [text], name)
        (folder / "searches.json").write_text('{"searches": [{"id": "x"}, 5]}')   # entries no reader could use
        self.start()
        self.assertEqual(self.hub.open(str(file)).searches.items, {})


if __name__ == "__main__":
    unittest.main()
