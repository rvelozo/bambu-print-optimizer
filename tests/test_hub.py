"""Opening projects in the app: paths, uploads, the recent list, and files that change on disk.

No slicing here: the hub runs without its worker, so runs stay queued, or the
slicer is replaced by a stub.
"""

import contextlib
import importlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from slicer_optimizer.project3mf import ProjectError

from .fixtures import MODEL_SETTINGS, PRINT_SETTINGS, make_project


def rewrite_setting(path: Path, key: str, value: str) -> None:
    """Save the project again with one print-wide value changed, as Bambu Studio would."""
    with zipfile.ZipFile(path) as z:
        entries = [(i, z.read(i.filename)) for i in z.infolist()]
    with zipfile.ZipFile(path, "w") as z:
        for info, data in entries:
            if info.filename == "Metadata/project_settings.config":
                data = (json.dumps({**PRINT_SETTINGS, key: value}, indent=4) + "\n").encode()
            z.writestr(info, data)


def project_bytes(settings: bytes | None = None, model: bytes | None = None) -> bytes:
    """A project file with these two entries as given (broken ones, to see what the app makes of them)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Metadata/project_settings.config", settings if settings is not None else json.dumps(PRINT_SETTINGS).encode())
        z.writestr("Metadata/model_settings.config", model if model is not None else MODEL_SETTINGS.encode())
    return buf.getvalue()


class HubTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.old_data = os.environ.get("SLICER_OPT_DATA")
        os.environ["SLICER_OPT_DATA"] = str(root / "data")
        from slicer_optimizer import server
        self.server = importlib.reload(server)
        self.hub = self.server.Hub(start_worker=False)
        (root / "work").mkdir()
        self.file = make_project(root / "work" / "part one.3mf")

    def tearDown(self):
        if self.old_data is None:
            os.environ.pop("SLICER_OPT_DATA", None)
        else:
            os.environ["SLICER_OPT_DATA"] = self.old_data
        importlib.reload(self.server)
        self.tmp.cleanup()

    def test_open_queues_a_baseline_per_plate(self):
        app = self.hub.open(str(self.file))
        runs = app.runs.current()
        self.assertEqual(sorted(r["plate"] for r in runs), [1, 2])
        self.assertTrue(all(r["kind"] == "baseline" and r["status"] == "queued" for r in runs))
        self.assertEqual(app.disk_state(), "same")
        self.assertIs(self.hub.open(self.file), app)  # opening again is the same project
        self.assertEqual(self.hub.waiting(), 2)

    def test_the_worker_takes_runs_queued_while_opening(self):
        # The baselines are queued while the project is being opened; the worker must find them.
        done = []
        original = self.server.App.process

        def fake_process(app, run_id):  # no slicing: just record it
            done.append(run_id)
            app.runs.update(run_id, status="done")

        self.server.App.process = fake_process
        try:
            hub = self.server.Hub(start_worker=True)
            app = hub.open(self.file)
            t0 = time.time()
            while len(done) < 2 and time.time() - t0 < 5:
                time.sleep(0.02)
        finally:
            self.server.App.process = original
        self.assertEqual(sorted(done), sorted(r["id"] for r in app.runs.current()))

    def test_removing_a_run_while_it_slices_keeps_the_worker(self):
        # The run list offers Remove on a trial while it slices. The worker's bookkeeping for the
        # removed run raised KeyError twice and ended the one thread that slices for every project.
        slicing, release = threading.Event(), threading.Event()
        res = SimpleNamespace(folder=Path(self.tmp.name), sha256="0" * 64, total_s=100.0, model_s=90.0, grams=10.0,
                              support_s=0.0, noise_s=0.0, samples=1, tolerance_s=0.5, wall_s=1.0, feature_s={},
                              version="02.08.02.61", tool_changes=None, layers=None, filament_g={})
        analysis = {"flow": {"cap": None, "near_cap_s": 0.0}, "filament": {}, "quality": None, "layers": []}

        def slice_bytes(data, plate, repeats=1, **kw):
            slicing.set()
            release.wait(5)
            return res

        originals = (self.server.slicing.slice_bytes, self.server.layers.load_or_build)
        self.server.slicing.slice_bytes = slice_bytes
        self.server.layers.load_or_build = lambda folder, plate: analysis
        try:
            hub = self.server.Hub(start_worker=False)
            app = hub.open(self.file)
            for r in app.runs.current():  # the baselines: not what this is about
                app.runs.update(r["id"], status="done")
            hub.worker.start()
            first = app.runs.add(1, [{"key": "bridge_speed", "value": "80", "object_id": None}], None, "trial")
            app.enqueue(first["id"])
            self.assertTrue(slicing.wait(5))
            self.assertEqual(app.runs.runs[first["id"]]["status"], "slicing")
            with app.runs.lock:  # what DELETE /runs/<id> does
                app.runs.runs.pop(first["id"])
                app.runs.save()
            release.set()
            second = app.runs.add(1, [{"key": "bridge_speed", "value": "90", "object_id": None}], None, "trial")
            app.enqueue(second["id"])
            t0 = time.time()
            while app.runs.runs[second["id"]]["status"] != "done" and time.time() - t0 < 5:
                time.sleep(0.02)
        finally:
            self.server.slicing.slice_bytes, self.server.layers.load_or_build = originals
        self.assertTrue(hub.worker.is_alive())
        self.assertEqual(app.runs.runs[second["id"]]["status"], "done")
        self.assertNotIn(first["id"], app.runs.runs)  # stays removed

    def test_a_saved_variant_stays_listed_for_the_print_log(self):
        # Prints offers search runs (every Optimize and Designer candidate) only when pinned
        app = self.hub.open(self.file)
        run = app.runs.add(1, [{"key": "bridge_speed", "value": "80", "object_id": None}], None, "search")
        sliced = SimpleNamespace(sha256="0" * 64, total_s=100.0, grams=10.0)
        original = self.server.slicing.slice_bytes
        self.server.slicing.slice_bytes = lambda data, plate, **kw: sliced
        try:
            out = Path(self.tmp.name) / "out"
            out.mkdir()
            first = app.save_run(run, str(out / "variant"), overwrite=False)
            app.save_run(run, str(out / "variant"), overwrite=True)  # saved again: listed once
            second = app.save_run(run, str(out / "other.3mf"), overwrite=False)
        finally:
            self.server.slicing.slice_bytes = original
        saved = app.runs.runs[run["id"]]
        self.assertTrue(saved["pinned"])
        self.assertEqual(saved["saved_as"], [first["saved"], second["saved"]])
        self.assertEqual(first["saved"], str(out / "variant.3mf"))

    def test_pasted_paths(self):
        quoted = f"'{self.file}'"
        escaped = str(self.file).replace(" ", "\\ ")
        self.assertEqual(self.hub.open(quoted).path, self.file.resolve())
        self.assertEqual(self.hub.open(escaped).path, self.file.resolve())
        with self.assertRaisesRegex(ProjectError, "no file"):
            self.hub.open(str(self.file.with_name("nope.3mf")))
        other = self.file.with_suffix(".stl")
        other.write_bytes(b"solid")
        with self.assertRaisesRegex(ProjectError, "not a .3mf"):
            self.hub.open(str(other))
        bad = self.file.with_name("broken.3mf")
        bad.write_bytes(b"not a zip")
        with self.assertRaisesRegex(ProjectError, "not a .3mf"):
            self.hub.open(str(bad))

    def test_changed_file_hides_runs_of_the_earlier_version(self):
        app = self.hub.open(self.file)
        first = {r["id"] for r in app.runs.current()}
        old_sha = app.runs.source_sha
        trial = app.runs.add(1, [{"key": "bridge_speed", "value": "80", "object_id": "4"}], None, "trial")

        os.utime(self.file, (time.time() + 5, time.time() + 5))  # touched, same bytes
        self.assertEqual(app.disk_state(), "same")

        rewrite_setting(self.file, "sparse_infill_density", "20%")
        self.assertEqual(app.disk_state(), "changed")
        app.load()
        self.assertEqual(app.disk_state(), "same")
        self.assertNotEqual(app.runs.source_sha, old_sha)
        now = {r["id"] for r in app.runs.current()}
        self.assertFalse(now & first)                  # new baselines for the new version
        self.assertEqual(app.runs.older(), 3)          # two old baselines and the trial
        self.assertEqual(app.runs.runs[trial["id"]]["status"], "cancelled")
        self.assertEqual(app.project.print_settings["sparse_infill_density"], "20%")

    def test_a_run_of_an_earlier_version_is_never_sliced_against_the_new_one(self):
        app = self.hub.open(self.file)
        run = app.runs.current()[0]
        rewrite_setting(self.file, "top_shell_layers", "3")
        app.load()
        app.runs.update(run["id"], status="queued")  # as if it had been queued before the reload
        app.process(run["id"])                        # returns before slicing anything
        self.assertEqual(app.runs.runs[run["id"]]["status"], "cancelled")

    def test_the_loaded_snapshot_is_what_gets_built(self):
        app = self.hub.open(self.file)
        before = app.project.source_bytes()
        rewrite_setting(self.file, "top_shell_layers", "9")
        self.assertEqual(app.project.source_bytes(), before)
        built = app.project.build([])
        with zipfile.ZipFile(io.BytesIO(built)) as z:
            cfg = json.loads(z.read("Metadata/project_settings.config"))
        self.assertEqual(cfg["top_shell_layers"], "5")

    def test_missing_file(self):
        app = self.hub.open(self.file)
        self.file.unlink()
        self.assertEqual(app.disk_state(), "missing")
        fresh = self.server.Hub(start_worker=False)  # after a restart the project can't load
        with self.assertRaises(self.server.NotFound):
            fresh.get(app.id)
        self.assertFalse(fresh.recent()[0]["exists"])

    def test_recent_list_and_forget(self):
        a = self.hub.open(self.file)
        second = make_project(self.file.with_name("second.3mf"))
        b = self.hub.open(second)
        self.assertEqual([p["id"] for p in self.hub.recent()], [b.id, a.id])
        self.hub.forget(a.id)
        self.assertEqual([p["id"] for p in self.hub.recent()], [b.id])
        self.hub.open(self.file)
        self.assertEqual([p["id"] for p in self.hub.recent()], [a.id, b.id])
        fresh = self.server.Hub(start_worker=False)  # the list survives a restart, unloaded
        item = fresh.recent()[0]
        self.assertEqual((item["name"], item["open"], item["exists"]), ("part one.3mf", False, True))
        self.assertIs(fresh.get(a.id).path, fresh.apps[a.id].path)
        with self.assertRaises(self.server.NotFound):
            fresh.get("../../etc")

    def test_upload_keeps_a_copy(self):
        data = self.file.read_bytes()
        app = self.hub.upload("dropped part.3mf", io.BytesIO(data), len(data))
        self.assertTrue(str(app.path).startswith(str(self.server.DATA.resolve() / "uploads")))
        self.assertEqual(app.path.read_bytes(), data)
        again = self.hub.upload("dropped part.3mf", io.BytesIO(data), len(data))
        self.assertEqual(again.id, app.id)
        item = next(p for p in self.hub.recent() if p["id"] == app.id)
        self.assertTrue(item["uploaded"])
        self.assertEqual(item["name"], "dropped part.3mf")
        with self.assertRaisesRegex(ProjectError, "not a .3mf"):
            self.hub.upload("notes.txt", io.BytesIO(b"x"), 1)
        with self.assertRaisesRegex(ProjectError, "junk.3mf is not a .3mf"):
            self.hub.upload("junk.3mf", io.BytesIO(b"garbage"), 7)
        with self.assertRaisesRegex(ProjectError, "stopped before"):
            self.hub.upload("short.3mf", io.BytesIO(data[:100]), len(data))
        leftovers = [p.name for p in (self.server.DATA / "uploads").iterdir() if p.is_file()]
        self.assertEqual(leftovers, [])

    def test_thumbnails(self):
        app = self.hub.open(self.file)
        png = app.thumbnail(1, small=True)               # no plate_1_small.png: falls back to plate_1.png
        self.assertEqual(png, bytes(range(256)) * 8)   # the fixture's plate_1.png
        self.assertIsNone(app.thumbnail(2, small=False))
        fresh = self.server.Hub(start_worker=False)
        self.assertEqual(fresh.thumbnail(app.id), png)  # read from the file on disk, project not loaded

    def test_pending_work_resumes_after_restart(self):
        app = self.hub.open(self.file)
        self.assertTrue(all(r["status"] == "queued" for r in app.runs.current()))
        fresh = self.server.Hub(start_worker=False)
        self.assertEqual(fresh.resume_pending(), ["part one.3mf"])
        self.assertEqual(fresh.worker.q.qsize(), 2)

    def test_a_project_that_cant_be_opened_doesnt_stop_the_others_from_resuming(self):
        # Whatever went wrong for one project came out of resume_pending and ended the start:
        # `slicer-opt serve` printed "Expecting value: line 1 column 1 (char 0)" and exited 2.
        a = self.hub.open(self.file)
        self.hub.open(make_project(self.file.with_name("second.3mf")))
        gone = self.hub.open(make_project(self.file.with_name("third.3mf")))
        gone.path.unlink()
        load = self.server.App.load

        def failing(app):
            if app.id == a.id:
                raise RuntimeError("one of its records can't be read")
            load(app)

        fresh = self.server.Hub(start_worker=False)
        err = io.StringIO()
        with mock.patch.object(self.server.App, "load", failing), contextlib.redirect_stderr(err):
            self.assertEqual(fresh.resume_pending(), ["second.3mf"])
        said = err.getvalue()  # and it says which, and why
        self.assertIn(f"not continuing the slices of {a.path}: RuntimeError: one of its records can't be read", said)
        self.assertIn(f"not continuing the slices of {gone.path}: {gone.path} was moved or deleted", said)

    def test_an_unreadable_record_doesnt_keep_a_project_from_opening(self):
        app = self.hub.open(self.file)
        for name in ("runs.json", "prints.json", "project.json"):
            (app.dir / name).write_text("{")  # cut short, as after a crash or a sync conflict
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            fresh = self.server.Hub(start_worker=False)
            self.assertEqual(fresh.resume_pending(), [])
            self.assertEqual(fresh.recent(), [])      # not listed until its file is opened again
            again = fresh.open(self.file)
        self.assertEqual(sorted(r["plate"] for r in again.runs.current()), [1, 2])  # starts over, with the current settings
        self.assertEqual(again.prints.items, [])
        self.assertEqual([p["id"] for p in fresh.recent()], [app.id])
        kept = sorted(p.name.split(".bad-")[0] for p in app.dir.iterdir() if ".bad-" in p.name)
        self.assertEqual(kept, ["prints.json", "project.json", "runs.json"])  # set aside, not deleted
        for what in ("list of runs", "print log", "project record"):
            self.assertIn(f"the {what} in {app.dir}", err.getvalue())

    def test_a_project_still_reading_its_file_doesnt_break_the_lists(self):
        # The hub lists a project before load() has read its file (the worker needs to find the runs
        # load() queues). For a 400 MB file that takes 0.2 s, and meanwhile the home page's list,
        # its thumbnails and the hub's own tick failed on project being None.
        app = self.hub.open(self.file)
        fresh = self.server.Hub(start_worker=False)
        loading = self.server.App(fresh, app.path)  # as Hub._create has it while load() runs
        fresh.apps[loading.id] = loading
        self.assertFalse(loading.ready)
        item = fresh.recent()[0]
        self.assertEqual((item["id"], item["open"]), (app.id, False))
        self.assertEqual(fresh.thumbnail(app.id), bytes(range(256)) * 8)  # from the file itself
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            fresh.tick_once()
        self.assertEqual(err.getvalue(), "")
        loading.load()
        self.assertTrue(loading.ready)
        self.assertTrue(fresh.recent()[0]["open"])

    def test_one_failing_step_doesnt_hold_the_others_back(self):
        # One try around all three steps: an optimization that raised kept the same project's
        # color plans from ever advancing.
        a = self.hub.open(self.file)
        b = self.hub.open(make_project(self.file.with_name("second.3mf")))
        ticked = []

        def broken():
            raise RuntimeError("boom")

        a.optimizations.tick = broken
        a.colorplans.tick = lambda: ticked.append("a colors")
        b.optimizations.tick = lambda: ticked.append("b optimize")
        b.colorplans.tick = lambda: ticked.append("b colors")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.hub.tick_once()
            self.hub.tick_once()
        self.assertEqual(ticked, ["a colors", "b optimize", "b colors"] * 2)
        self.assertIn("part one.3mf: advancing its optimizations failed", err.getvalue())
        self.assertEqual(err.getvalue().count("RuntimeError: boom"), 1)  # logged once, not every two seconds

    def test_removing_a_project_stops_its_slices(self):
        # "Remove from list" only hid it: its plates went on slicing where nobody could see or stop
        # them, and every start of the app continued them.
        slicing_now, stopped = threading.Event(), threading.Event()

        def slice_bytes(data, plate, **kw):
            slicing_now.set()
            stopped.wait(5)
            raise self.server.slicing.SliceError(f"slicing plate {plate} was stopped")

        def stop_all():
            stopped.set()
            return 1

        with mock.patch.object(self.server.slicing, "slice_bytes", slice_bytes), \
                mock.patch.object(self.server.slicing, "stop_all", stop_all):
            hub = self.server.Hub(start_worker=False)
            app = hub.open(self.file)
            hub.worker.start()
            self.assertTrue(slicing_now.wait(5))
            self.assertEqual(hub.waiting(), 2)
            hub.forget(app.id)
            self.assertTrue(stopped.is_set())  # the slice in progress
            t0 = time.time()
            while hub.worker.current is not None and time.time() - t0 < 5:
                time.sleep(0.01)
        self.assertEqual((hub.waiting(), hub.recent(), list(hub.apps)), (0, [], []))
        self.assertTrue(hub.worker.is_alive())
        stored = json.loads((app.dir / "runs.json").read_text())["runs"]
        self.assertEqual({r["status"] for r in stored} - {"queued", "slicing"}, set())  # none failed: they wait
        with self.assertRaises(self.server.NotFound):  # a page left open on it doesn't bring it back
            hub.get(app.id)
        fresh = self.server.Hub(start_worker=False)  # nor does the next start
        self.assertEqual(fresh.resume_pending(), [])
        again = fresh.open(self.file)  # opening its file does
        self.assertEqual([r["status"] for r in again.runs.current()], ["queued", "queued"])
        self.assertEqual(fresh.worker.q.qsize(), 2)
        self.assertEqual(self.server.Hub(start_worker=False).resume_pending(), ["part one.3mf"])

    def test_forget_takes_only_a_project_id(self):
        # the id went into a path unchecked: ../../<folder> rewrote any project.json on the disk
        self.hub.open(self.file)
        victim = Path(self.tmp.name) / "victim"
        victim.mkdir()
        theirs = '// another tool\'s file\n{"name": "x",}\n'
        (victim / "project.json").write_text(theirs)
        for pid in (os.path.relpath(victim, self.server.DATA / "projects"), "", "0123456789abcdef"):
            with self.assertRaises(self.server.NotFound):
                self.hub.forget(pid)
        self.assertEqual((victim / "project.json").read_text(), theirs)

    def test_nothing_is_started_once_the_app_is_quitting(self):
        done = []
        with mock.patch.object(self.server.App, "process", lambda app, run_id: done.append(run_id)):
            hub = self.server.Hub(start_worker=False)
            app = hub.open(self.file)  # two runs waiting
            hub.stopping = True
            hub.worker.start()
            hub.worker.join(5)
        self.assertFalse(hub.worker.is_alive())
        self.assertEqual(done, [])
        self.assertEqual({r["status"] for r in app.runs.current()}, {"queued"})  # for the next start

    def test_a_file_that_cant_be_opened_leaves_no_copy(self):
        # Only "not a zip" was cleaned up. These left their copy (up to 1 GB each) in the data folder.
        good = self.file.read_bytes()
        broken = {"model settings that aren't XML": project_bytes(model=b"<config><object id='1'></config>"),
                  "settings that aren't JSON": project_bytes(settings=b"{not json"),
                  "settings of another shape": project_bytes(settings=b"[1, 2, 3]")}
        for what, data in broken.items():
            with self.assertRaises(ProjectError, msg=what) as c:
                self.hub.upload("dropped.3mf", io.BytesIO(data), len(data))
            self.assertIn("dropped.3mf", str(c.exception), what)
        with self.assertRaisesRegex(ProjectError, "not a .3mf"):
            self.hub.upload(".3mf", io.BytesIO(good), len(good))  # no name to keep it under
        with mock.patch.object(self.hub, "open", side_effect=RuntimeError("couldn't open it after all")):
            with self.assertRaises(RuntimeError):
                self.hub.upload("fine.3mf", io.BytesIO(good), len(good))
        uploads = self.server.DATA / "uploads"
        self.assertEqual(sorted(p.name for p in uploads.rglob("*")) if uploads.exists() else [], [])
        kept = self.hub.upload("fine.3mf", io.BytesIO(good), len(good))  # and a good one is still kept
        self.assertEqual(kept.path.read_bytes(), good)

    def test_a_file_with_broken_content_is_refused_in_words(self):
        bad = self.file.with_name("broken model.3mf")
        bad.write_bytes(project_bytes(model=b"<config><object id='1'></config>"))
        with self.assertRaisesRegex(ProjectError, "broken model.3mf: Metadata/model_settings.config is not well-formed XML"):
            self.hub.open(bad)
        self.assertEqual(self.hub.apps, {})

    def test_a_picture_too_large_to_be_one_is_not_read(self):
        # A 300 kB project held a 300 MB "plate picture": asking for it took the app from 27 to 640 MB
        big = self.file.with_name("big picture.3mf")
        with zipfile.ZipFile(self.file) as src, zipfile.ZipFile(big, "w", zipfile.ZIP_DEFLATED) as out:
            for info in src.infolist():
                huge = info.filename == "Metadata/plate_1.png"
                out.writestr(info.filename, b"\0" * (self.server.MAX_THUMBNAIL + 1) if huge else src.read(info))
        self.assertLess(big.stat().st_size, 100_000)
        app = self.hub.open(big)
        self.assertIsNone(app.thumbnail(1, small=False))
        self.assertIsNone(self.server.Hub(start_worker=False).thumbnail(app.id))  # read from the file on disk
        with mock.patch.object(self.server, "MAX_THUMBNAIL", self.server.MAX_THUMBNAIL + 1):
            self.assertEqual(len(app.thumbnail(1, small=False)), self.server.MAX_THUMBNAIL)  # at the limit: served

    def test_a_variant_is_never_saved_over_the_project_under_another_spelling(self):
        other = self.file.with_name(self.file.name.upper())
        if not other.exists():
            self.skipTest("this volume tells PART ONE.3MF from part one.3mf")
        app = self.hub.open(self.file)
        before = self.file.read_bytes()
        run = app.runs.add(1, [{"key": "bridge_speed", "value": "80", "object_id": None}], None, "trial")
        sliced = SimpleNamespace(sha256="0" * 64, total_s=100.0, grams=10.0)
        with mock.patch.object(self.server.slicing, "slice_bytes", lambda data, plate, **kw: sliced):
            with self.assertRaisesRegex(ProjectError, "refusing to overwrite the source project"):
                app.save_run(run, str(other), overwrite=True)  # what the Save dialog's "Replace" sends
        self.assertEqual(self.file.read_bytes(), before)

    def test_only_hex_colors_reach_the_page(self):
        # a filament's color goes into style attributes on the page
        f = make_project(self.file.with_name("colors.3mf"),
                         {**PRINT_SETTINGS, "filament_colour": ["#FFFFFF", 'red" onmouseover="alert(1)']})
        info = self.hub.open(f).project_info()
        self.assertEqual([x["colour"] for x in info["filaments"]], ["#FFFFFF", None])


class Dialogs(unittest.TestCase):
    """The macOS Open and Save dialogs, without opening one: the command each would run is looked
    at, and run only with a script in its place that returns its arguments."""

    def setUp(self):
        from slicer_optimizer import paths, server
        self.paths, self.server = paths, server

    def command(self, call, *args):
        done = SimpleNamespace(returncode=0, stdout="/somewhere/chosen.3mf\n", stderr="")
        with mock.patch.object(self.paths, "MAC", True), \
                mock.patch.object(self.server.subprocess, "run", return_value=done) as run:
            self.assertEqual(call(*args), "/somewhere/chosen.3mf")
        return run.call_args.args[0]

    def test_values_are_arguments_never_script(self):
        # a variant's suggested name comes from the project's name, which comes from anywhere
        name = '-eproperty x : (do shell script "echo ran") --.3mf'
        save = self.command(self.server.choose_save_path, Path("/tmp"), name, "Save this variant as")
        self.assertEqual(save[save.index("--"):], ["--", "/tmp", name, "Save this variant as"])
        self.assertNotIn(name, " ".join(save[:save.index("--")]))  # nowhere in the script itself
        pick = self.command(self.server.choose_project, Path("/tmp"))
        self.assertEqual(pick[pick.index("--"):], ["--", "/tmp"])
        self.assertIn("Open a Bambu Studio or Snapmaker Orca project", " ".join(pick))  # both slicers' files open here

    @unittest.skipUnless(os.uname().sysname == "Darwin", "needs macOS")
    def test_osascript_hands_them_over_as_they_are(self):
        import subprocess
        name = '-eproperty x : (do shell script "echo ran") --.3mf'
        save = self.command(self.server.choose_save_path, Path("/tmp"), name, "-s o")
        echo = ["on run argv", 'return (item 1 of argv) & "|" & (item 2 of argv) & "|" & (item 3 of argv)', "end run"]
        cmd = ["osascript"] + [x for line in echo for x in ("-e", line)] + save[save.index("--"):]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        self.assertEqual((out.returncode, out.stdout.strip()), (0, f"/tmp|{name}|-s o"), out.stderr)


if __name__ == "__main__":
    unittest.main()
