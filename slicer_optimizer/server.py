"""Local web app: open Bambu Studio and Snapmaker Orca projects, slice changes, compare runs.

    slicer-opt serve [PROJECT.3mf] [--port 8765]
    slicer-opt open [PROJECT.3mf ...]    # start the app if needed, open projects in the browser

The home page (/) lists recent projects and opens new ones: the macOS Open
dialog, a pasted path, or a file dropped on the page (dropped files are copied
into the app's data folder, because a browser doesn't reveal where a file came
from). Each project has its own page at /p/<id>/ and its API under /api/p/<id>/.

One worker thread slices for every open project, one slice at a time, so the
pages stay responsive and slices never compete for the CPU. Runs are stored per
project file in the app data folder, so they survive restarts; the numbers
themselves come from the slice cache (slicing.py). A project is read once into
memory; when the file changes on disk the page offers to reload it, and runs of
the earlier version are kept but hidden.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import mimetypes
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__, fmt, layers, metrics, paths, quality, settings, slicers, slicing, stores
from .prints import ISSUES, OUTCOMES, PrintLog
from .project3mf import Change, Project, ProjectError
from .trial import PlannedChange, Trial, save_variant

METRICS_VERSION = 15  # bump to recompute stored run metrics (from each run's own cached slice) on startup
DATA = paths.data_dir()
PACKAGE = Path(__file__).parent
WEB = PACKAGE / "web"
MAX_UPLOAD = 1 << 30
MAX_BODY = 1 << 20       # a JSON request body; the largest the pages send is a few kB
MAX_THUMBNAIL = 8 << 20  # a plate picture; the slicers save 512 px PNGs of well under 1 MB
PENDING = ("queued", "slicing", "analysing")
PROJECT_ID = re.compile(r"[0-9a-f]{16}")
RUN_KEYS = ("id", "plate", "changes", "source_sha", "created")  # what every stored run has


class NotFound(ProjectError):
    pass


class WrongMediaType(ProjectError):
    pass


def project_id(path: Path) -> str:
    return hashlib.sha1(str(Path(path).resolve()).encode()).hexdigest()[:16]


def project_dir(project_path: Path) -> Path:
    return DATA / "projects" / project_id(project_path)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def code_fingerprint() -> str:
    """A hash of the app's code on disk (its *.py and *.json files), which every edit, commit or
    update changes. The pages (web/) are read from disk on each request, so they don't count."""
    h = hashlib.sha256()
    for f in sorted(PACKAGE.glob("*.py")) + sorted(PACKAGE.glob("*.json")):
        try:
            h.update(f.name.encode() + b"\0" + f.read_bytes() + b"\0")
        except OSError:  # removed while being read: the next look sees the new set
            pass
    return h.hexdigest()[:16]


CODE = code_fingerprint()  # the code this process runs; /api/health reports it, the launcher compares


def stale_code() -> bool:
    """The code on disk changed since this process started (an update, a commit, an edit)."""
    return code_fingerprint() != CODE


def studio_of(run: dict) -> str | None:
    """The slicer tag that measured a run (Bambu Studio: its version): recorded on the run, or its
    cache folder's suffix."""
    return run.get("bambu_studio") or slicing.version_of_folder(run.get("folder"))


class Runs:
    """Persisted runs of one project file. A run is one slice of one plate of one version of the file."""

    def __init__(self, folder: Path):
        self.dir = folder
        self.dir.mkdir(parents=True, exist_ok=True)
        self.file = self.dir / "runs.json"
        self.lock = threading.RLock()
        self.runs: dict[str, dict] = {}
        self.source_sha: str | None = None  # the version that's loaded (App.load sets it)
        self.studio: str | None = None      # the installed slicer's tag (App.load and App.sync_version set it)
        self.closed = False                 # the project was removed from the list: nothing more is written
        stored = stores.read_json(self.file, {}, "list of runs").get("runs")
        for r in stored if isinstance(stored, list) else []:
            if not isinstance(r, dict) or any(k not in r for k in RUN_KEYS):
                continue  # not a run this app wrote
            if r.get("status") not in ("done", "error", "cancelled"):
                r["status"] = "queued"
            if r.get("changes") and r.get("kind") not in ("reference", "revert"):
                r["label"] = settings.change_label(r["changes"])  # names by setting, not by key
            self.runs[r["id"]] = r

    def save(self) -> None:
        with self.lock:
            if self.closed:
                return  # a slice that was still running when the project was removed must not write over
                        # what the project stores once its file is opened again
            stores.write_json(self.file, {"runs": list(self.runs.values())})

    def measured_now(self, run: dict) -> bool:
        """Whether a run's numbers compare with new slices: it isn't done yet, or the installed slicer
        sliced it. Another version slices the same bytes to other times (Bambu Studio 02.08.04.57 vs
        02.08.02.61: −16 s on the v7 rails), so mixing them would credit a setting with the difference."""
        return run.get("status") != "done" or self.studio is None or studio_of(run) in (None, self.studio)

    def current(self) -> list[dict]:
        """Runs of the loaded version of the file, measured with the installed slicer, oldest first."""
        with self.lock:
            return sorted((r for r in self.runs.values() if r["source_sha"] == self.source_sha and self.measured_now(r)),
                          key=lambda r: r["created"])

    def older(self) -> int:
        with self.lock:
            return sum(1 for r in self.runs.values() if r["source_sha"] != self.source_sha)

    def other_version(self) -> list[dict]:
        """Done runs of the loaded file measured with another slicer version: hidden until re-measured."""
        with self.lock:
            return sorted((r for r in self.runs.values() if r["source_sha"] == self.source_sha and not self.measured_now(r)),
                          key=lambda r: r["created"])

    def find(self, plate: int, changes: list[dict]) -> dict | None:
        key = _changes_key(changes)
        with self.lock:
            for r in self.runs.values():
                if r["plate"] == plate and _changes_key(r["changes"]) == key and r["source_sha"] == self.source_sha:
                    return r
        return None

    def add(self, plate: int, changes: list[dict], label: str | None, kind: str) -> dict:
        with self.lock:
            existing = self.find(plate, changes)
            if existing:
                return existing
            run = {"id": uuid.uuid4().hex[:10], "plate": plate, "changes": changes, "kind": kind,
                   "label": label or settings.change_label(changes), "status": "queued", "created": time.time(),
                   "source_sha": self.source_sha}
            self.runs[run["id"]] = run
            self.save()
        return run

    def update(self, run_id: str, **fields) -> None:
        with self.lock:
            run = self.runs.get(run_id)
            if run is None:
                return  # removed while it was being sliced: it stays removed
            run.update(fields)
            self.save()


def _changes_key(changes: list[dict]) -> str:
    """The same changes give the same key, in any order. Sorted by their JSON: a value can be None
    (an override removed), a string or a list (per-filament values), which don't compare."""
    entries = [(c["key"], c.get("value"), c.get("object_id")) + ((c["part_id"],) if c.get("part_id") else ())
               for c in changes]
    return json.dumps(sorted(entries, key=json.dumps))




class Worker(threading.Thread):
    """Slices one run at a time for every open project. Priority 0 (your trials) goes before
    1 (search candidates), and both before 2 (runs recomputed after an update)."""

    def __init__(self, hub: "Hub"):
        super().__init__(daemon=True)
        self.hub = hub
        self.q: queue.PriorityQueue[tuple[int, int, str, str]] = queue.PriorityQueue()
        self.seq = 0
        self.lock = threading.Lock()
        self.current: tuple[str, str] | None = None  # (project id, run id)

    def put(self, project: str, run_id: str, priority: int) -> None:
        with self.lock:
            self.seq += 1
            self.q.put((priority, self.seq, project, run_id))

    def run(self) -> None:
        while True:
            _, _, pid, run_id = self.q.get()
            if self.hub.stopping:
                return  # quitting: what's queued stays queued and runs next time
            app = self.hub.apps.get(pid)
            run = app.runs.runs.get(run_id) if app else None
            if run is None or run.get("status") != "queued":
                continue  # removed, cancelled or already done
            self.current = (pid, run_id)
            try:
                app.process(run_id)
            except Exception as e:  # keep the worker alive; report on the run
                if self.hub.stopping:
                    return  # quitting stopped this slice; it stays pending and runs next time
                if app.closed:
                    continue  # removed from the list, which stopped this slice: it runs when the file is opened again
                try:
                    app.runs.update(run_id, status="error", error=f"{type(e).__name__}: {e}",
                                    trace=traceback.format_exc()[-2000:])
                except Exception:  # the report itself failed: log it, the worker slices for every project
                    traceback.print_exc()
            finally:
                self.current = None


class App:
    """One project file: what's loaded from it, its runs, searches and print log."""

    def __init__(self, hub: "Hub", path: Path):
        self.hub = hub
        self.path = path
        self.id = project_id(path)
        self.dir = DATA / "projects" / self.id
        self.lock = threading.RLock()
        self.runs = Runs(self.dir)
        self.prints = PrintLog(self.dir)
        self.extensions: dict[str, callable] = {}  # the designer registers its API routes here
        self.sections: dict[tuple, dict] = {}       # recent cross-sections
        self.project: Project | None = None        # None until load() has read the file
        self.closed = False                         # Hub.forget took it off the list
        self.stat: tuple[int, int] | None = None
        self._disk: tuple[tuple[int, int], str] | None = None  # (stat, sha) of the file as last checked
        from . import designer, multicolor, optimize, overview
        designer.register(self)
        optimize.register(self)
        overview.register(self)
        multicolor.register(self)
        # Hub._create calls load() once the hub knows this project, so the worker can find
        # the runs load() queues.

    def load(self) -> None:
        """Read the file (again) and queue what this version still needs."""
        try:
            st = self.path.stat()  # before reading: a write after this shows up as a change
            data = self.path.read_bytes()
        except FileNotFoundError as e:
            raise ProjectError(f"{self.path} was moved or deleted") from e
        try:
            project = Project(self.path, data=data)
            if not isinstance(project.print_settings, dict):
                raise ProjectError(f"{self.path.name} is not a Bambu Studio or Snapmaker Orca project (its settings can't be read)")
        except ProjectError:
            raise
        except Exception as e:  # a file from anywhere: broken XML or JSON inside, a zip Python can't unpack
            raise ProjectError(f"{self.path.name} can't be read as a project ({type(e).__name__}: {e})") from e
        sha = _sha(data)
        with self.lock:
            self.project = project
            self.stat = (st.st_mtime_ns, st.st_size)
            self._disk = (self.stat, sha)
            self.sections.clear()
            with self.runs.lock:
                self.runs.source_sha = sha
                self.runs.studio = project.slicer.tag()
                for r in self.runs.runs.values():
                    if r["source_sha"] != sha and r["status"] == "queued":
                        r["status"] = "cancelled"
                        r["error"] = "the file changed before this was sliced"
                self.runs.save()
        for plate in project.plates:
            if plate.object_ids:  # an empty plate has nothing to slice
                self.runs.add(plate.index, [], "Current settings", "baseline")
        with self.runs.lock:
            mine = sorted((r for r in self.runs.runs.values() if r["source_sha"] == sha), key=lambda r: r["created"])
        for r in mine:
            if r["status"] == "queued":
                self.enqueue(r["id"], 1 if r.get("kind") == "search" else 0)
            elif r["status"] != "done":
                continue
            elif not self.runs.measured_now(r):
                # Another version of the slicer measured it. Only the current settings are sliced again on their
                # own (every comparison needs them); the rest wait behind the page's "Re-measure" note.
                if not r["changes"]:
                    self.enqueue(r["id"], 0)
            elif not self._folder_ok(r) or r.get("metrics", {}).get("v") != METRICS_VERSION:
                # Metrics recomputed from the run's own slice after an update (sliced again only if the
                # cache lost it); your new trials go first.
                self.enqueue(r["id"], 2)

    def sync_version(self) -> None:
        """Notice the slicer updated (or downgraded) while the app runs: slice the current settings again."""
        v = self.project.slicer.tag()
        with self.runs.lock:
            if v == self.runs.studio:
                return
            self.runs.studio = v
            again = [r for r in self.runs.runs.values()
                     if r["source_sha"] == self.runs.source_sha and not r["changes"] and not self.runs.measured_now(r)]
        for r in again:
            self.enqueue(r["id"], 0)

    def remeasure(self) -> int:
        """Slice every run hidden for another slicer version again, after your trials and searches."""
        runs = self.runs.other_version()
        for r in runs:
            self.enqueue(r["id"], 2)
        return len(runs)

    def needs_slice(self, run: dict) -> bool:
        """Asked for again: not measured (yet, or it failed), or measured with another slicer version."""
        return run["status"] in ("queued", "error", "cancelled") or not self.runs.measured_now(run)

    def usable(self, run: dict | None) -> bool:
        """Done, with numbers from the installed slicer: safe to compare with other runs."""
        return run is not None and run.get("status") == "done" and self.runs.measured_now(run)

    @property
    def ready(self) -> bool:
        """Whether the file has been read. The hub lists a project before load() finishes, so the
        worker can find the runs load() queues; until then there is nothing to answer requests with."""
        return self.project is not None

    def disk_state(self) -> str:
        """'same', 'changed' (the file on disk differs from what's loaded) or 'missing'."""
        try:
            st = self.path.stat()
        except OSError:
            return "missing"
        key = (st.st_mtime_ns, st.st_size)
        if key == self.stat:
            return "same"
        if self._disk is None or self._disk[0] != key:  # read it once per new mtime/size, not on every poll
            try:
                self._disk = (key, _sha(self.path.read_bytes()))
            except OSError:
                return "missing"
        return "same" if self._disk[1] == self.runs.source_sha else "changed"

    def _folder_ok(self, run: dict) -> bool:
        return slicing.folder_complete(run.get("folder"))

    def _own_slice(self, run: dict) -> slicing.SliceResult | None:
        """The run's own slice, when only its metrics need recomputing: in its cache folder and from the
        installed slicer (or none is installed to slice with). Read, never sliced again."""
        folder = run.get("folder")
        installed = self.project.slicer.tag()
        if not folder or (installed is not None and slicing.version_of_folder(folder) != installed):
            return None
        return slicing.load_result(folder, run["plate"])

    def enqueue(self, run_id: str, priority: int = 0) -> None:
        self.runs.update(run_id, status="queued")
        self.hub.worker.put(self.id, run_id, priority)

    def changes_of(self, run: dict) -> list[Change]:
        return [Change(c["key"], tuple(c["value"]) if isinstance(c.get("value"), list) else c.get("value"),
                       c.get("object_id"), c.get("part_id")) for c in run["changes"]]

    def process(self, run_id: str) -> None:
        with self.lock:
            project, sha = self.project, self.runs.source_sha
        run = self.runs.runs.get(run_id)
        if run is None:
            return  # removed after the worker picked it up
        if run["source_sha"] != sha:
            self.runs.update(run_id, status="cancelled", error="the file changed before this was sliced")
            return
        res = self._own_slice(run)
        if res is not None:  # new metrics for a slice that's already measured: no building, no slicing
            self.runs.update(run_id, status="analysing", started=time.time(), error=None, trace=None)
        else:
            data = project.build(self.changes_of(run)) if run["changes"] else project.source_bytes()
            self.runs.update(run_id, status="slicing", started=time.time(), error=None, trace=None)
            res = slicing.slice_bytes(data, run["plate"], repeats=2 if run["kind"] == "baseline" else 1,
                                      slicer=project.slicer)
            if run_id not in self.runs.runs:
                return  # removed while slicing: the slice stays in the cache, nothing to analyse
            self.runs.update(run_id, status="analysing")
        t0 = time.monotonic()
        analysis = layers.load_or_build(res.folder, run["plate"])
        # what reading the G-code takes (not loading a reading kept from before): time estimates use it
        analysis_s = analysis.get("build_s", time.monotonic() - t0)
        feature_s, feature_from = res.feature_s, "slicer"
        if not feature_s:
            # Snapmaker Orca reports no time per feature: this app's time model (it matches the
            # slicer's total to the second on the U1) splits it
            feature_s, feature_from = analysis.get("time_by_feature") or {}, "model"
        support_s = sum(v for k, v in feature_s.items() if k.startswith("Support"))
        self.runs.update(run_id, status="done", folder=str(res.folder), sha=res.sha256, bambu_studio=res.version, metrics={
            "v": METRICS_VERSION,
            "total_s": res.total_s, "model_s": res.model_s, "grams": res.grams,
            "support_s": round(support_s, 2), "noise_s": res.noise_s, "samples": res.samples,
            "tolerance_s": round(res.tolerance_s, 2), "wall_s": res.wall_s, "analysis_s": round(analysis_s, 2),
            "feature_s": {k: round(v, 2) for k, v in feature_s.items()}, "feature_s_from": feature_from,
            # counted from the toolpaths: the same as the slicer's figure where it writes one (owl 1756,
            # column plate 80), and right where it writes none (no prime tower: 688 on a 4-head plate it read as 0)
            "tool_changes": (analysis.get("filaments") or {}).get("tool_changes", res.tool_changes),
            "pauses": analysis.get("pauses") or [],
            "layers": res.layers,
            "filament_g": {str(k): round(v, 3) for k, v in res.filament_g.items()},
            # where the plastic goes (counted from the toolpaths), for multi-filament plates
            "tower_g": (analysis.get("filaments") or {}).get("tower_g"),
            "flush_g": (analysis.get("filaments") or {}).get("flush_g"),
            "support_g": (analysis.get("filaments") or {}).get("support_g"),
            "part_g": (analysis.get("filaments") or {}).get("part_g"),
            "near_cap_s": analysis["flow"]["near_cap_s"] if analysis["flow"]["cap"] else None,
            "flow_cap": analysis["flow"]["cap"],
            "cost": None if (c := metrics.filament_cost(res, analysis["filament"])) is None else round(c, 3),
            "filament": analysis["filament"].get("name"),
            "quality": analysis.get("quality"),
            # presets a re-basing slicer (Snapmaker Orca) couldn't load: the slice then used the file's own values
            "rebase_missing": list(getattr(res, "rebase_missing", None) or []),
        }, goals=metrics.run_metrics(res, analysis))

    # ---- API data ------------------------------------------------------------------

    def project_info(self) -> dict:
        pr = self.project
        meta = self.hub.meta(self.id)
        plates = []
        for p in pr.plates:
            objs = []
            for o in pr.objects_on_plate(p.index):
                objs.append({"id": o.id, "name": o.name, "copies": p.object_ids.count(o.id),
                             "overrides": o.overrides, "filament": pr.filament_for(o),
                             "parts": [{"id": x.id, "name": x.name, "overrides": x.overrides} for x in o.parts if x.overrides]})
            plates.append({"index": p.index, "name": p.name, "objects": objs, "settings": p.settings,
                           "pause_notes": pr.pause_notes(p.index),
                           "thumbnail": _thumbnail_name(pr.source_bytes(), p.index) is not None})
        uploaded = bool(meta.get("uploaded"))
        colours = pr.print_settings.get("filament_colour") or []
        # a color goes into the page's style attributes: only a hex color gets there
        filaments = [{"slot": i + 1, "name": n, "colour": fmt.safe_color(colours[i]) if i < len(colours) else None}
                     for i, n in enumerate(pr.print_settings.get("filament_settings_id") or [])]
        return {"id": self.id, "name": meta.get("name") or pr.path.name, "path": str(pr.path),
                "uploaded": uploaded, "save_dir": str(Path.home() / "Downloads") if uploaded else str(pr.path.parent),
                "studio_version": pr.studio_version, "bambu_studio": pr.slicer.tag(), "dialogs": paths.MAC,
                "slicer": {"id": pr.slicer.id, "name": pr.slicer.name, "version": pr.slicer.version(),
                           "installed": pr.slicer.installed(), "hint": pr.slicer.setup_hint()},
                "application": pr.application,
                "printer": pr.print_settings.get("printer_settings_id"),
                "process": pr.print_settings.get("print_settings_id"), "plates": plates,
                "filaments": filaments,
                "modified": pr.modified_vs_system(), "disk": self.disk_state()}

    def runs_view(self) -> dict:
        self.sync_version()
        bases = self.baselines()
        runs = [self.run_view(r, bases.get(r["plate"])) for r in self.runs.current()]
        current = self.hub.worker.current
        return {"runs": runs, "older": self.runs.older(), "other_version": self.other_version_note(),
                "waiting": self.hub.waiting(), "active": current[1] if current and current[0] == self.id else None,
                "disk": self.disk_state(), "stale": stale_code()}

    def other_version_note(self) -> dict | None:
        """The runs hidden because another slicer version measured them, and what re-measuring would take.
        The time is an estimate: what slicing and reading them took then (with that version)."""
        runs = self.runs.other_version()
        if not runs:
            return None
        est = 0.0
        for r in runs:
            m = r.get("metrics") or {}
            wall = m.get("wall_s") or 0.0
            est += wall + (m["analysis_s"] if m.get("analysis_s") is not None else wall)
        return {"n": len(runs), "versions": sorted({slicers.label_of(studio_of(r)) for r in runs}),
                "installed": slicers.label_of(self.runs.studio), "estimate_s": round(est)}

    def keys(self, q: str, plate: int | None) -> list[dict]:
        pr = self.project
        q = q.lower().strip()
        objs = pr.objects_on_plate(plate) if plate else []
        out = []
        for k in sorted(pr.print_settings):
            if q and q not in k.lower():
                continue
            v = pr.print_settings[k]
            if isinstance(v, list) and len(v) > 8:
                continue
            item = {"key": k, "print_wide": pr.used(k), "group": pr.presets.group(k),  # the value sliced, not only the file's
                    "default": pr.presets.process_default(k)}
            if objs:
                item["objects"] = {o.id: pr.effective(k, o) for o in objs}
            out.append(item)
            if len(out) >= 60:
                break
        return out

    def run_view(self, run: dict, base: dict | None = None) -> dict:
        view = {k: v for k, v in run.items() if k not in ("trace",)}
        view["bambu_studio"] = studio_of(run)
        view["slicer_label"] = slicers.label_of(view["bambu_studio"]) if view["bambu_studio"] else None
        view["goals"] = self.goals_of(run, base)
        if self.hub.worker.current == (self.id, run["id"]):
            view["active"] = True
        return view

    def baselines(self) -> dict[int, dict]:
        """The current settings' run of each plate, for scoring many runs against it."""
        with self.runs.lock:
            return {r["plate"]: r for r in self.runs.runs.values()
                    if not r["changes"] and r["source_sha"] == self.runs.source_sha and self.runs.measured_now(r)}

    def quality_of(self, run: dict, base: dict | None = None) -> dict | None:
        """The run's quality aspects scored against the plate's current settings (quality.score)."""
        base = base if base is not None else self.baseline(run["plate"])
        if not (self.usable(run) and self.usable(base)):
            return None  # never across slicer versions, nor against numbers being replaced
        return quality.score((run.get("metrics") or {}).get("quality"), ((base or {}).get("metrics") or {}).get("quality"))

    def goals_of(self, run: dict, base: dict | None = None) -> dict | None:
        """The run's goals, with quality relative to the plate's current settings (100 = as good as now).
        None until it's done, and for runs measured with another slicer version."""
        goals = run.get("goals")
        if goals is None or not self.usable(run):
            return None
        s = self.quality_of(run, base)
        return {**goals, "quality": s["index"] if s else None, "quality_worst": s["worst"] if s else None}

    def suggested_name(self, run: dict) -> str:
        name = self.hub.meta(self.id).get("name") or self.path.name
        stem = re.sub(r"\.3mf$", "", name, flags=re.I)
        safe = settings.file_label(run["changes"])[:60].strip()
        return f"{stem} - {safe}.3mf"

    def save_run(self, run: dict, dest: str, overwrite: bool) -> dict:
        if not run["changes"]:
            raise ProjectError("this run has no changes to save")
        if run["source_sha"] != self.runs.source_sha:
            raise ProjectError("this run is from an earlier version of the file")
        if not self.runs.measured_now(run):
            raise ProjectError(f"this run was measured with {slicers.label_of(studio_of(run))}; "
                               f"re-measure it with {slicers.label_of(self.runs.studio)} first")
        dest_path = Path(os.path.expanduser(dest))
        if dest_path.suffix.lower() != ".3mf":
            dest_path = dest_path.with_name(dest_path.name + ".3mf")
        if paths.same_file(dest_path, self.path):  # under any spelling (lid.3mf for Lid.3mf), before anything is sliced
            raise ProjectError("refusing to overwrite the source project; pick another file name")
        project = self.project
        data = project.build(self.changes_of(run))
        res = slicing.slice_bytes(data, run["plate"], slicer=project.slicer)  # from cache: same bytes, same numbers
        base = self.baseline(run["plate"])
        base_res = slicing.slice_bytes(project.source_bytes(), run["plate"], slicer=project.slicer)
        planned = [PlannedChange(c, "print-wide" if c.object_id is None else f"object {c.object_id}", "", False)
                   for c in self.changes_of(run)]
        trial = Trial(run["plate"], planned, base_res, res, data)
        path, prov = save_variant(project, trial, dest_path, overwrite=overwrite)
        # A saved variant is one you may print: keep it listed (Prints offers pinned and saved runs)
        saved_as = [p for p in run.get("saved_as") or [] if p != str(path)] + [str(path)]
        self.runs.update(run["id"], pinned=True, saved_as=saved_as)
        return {"saved": str(path), "provenance": str(prov), "baseline_run": base["id"] if base else None}

    def baseline(self, plate: int) -> dict | None:
        """The plate's current-settings run; None while it only has another slicer version's numbers."""
        run = self.runs.find(plate, [])
        return run if run is None or self.runs.measured_now(run) else None

    def thumbnail(self, plate: int, small: bool) -> bytes | None:
        data = self.project.source_bytes()
        return _read_thumbnail(data, _thumbnail_name(data, plate, small))

    def log_print(self, body: dict) -> dict:
        run = self.runs.runs.get(body.get("run_id") or "")
        if run is None:
            raise ProjectError("pick the run you printed")
        if run.get("status") != "done":
            raise ProjectError("that run hasn't been sliced yet")
        m = run["metrics"]
        return self.prints.add({**body, "plate": run["plate"], "label": run["label"], "sha": run.get("sha"),
                                "bambu_studio": studio_of(run),
                                "printer": self.project.print_settings.get("printer_settings_id"),
                                "filament": m.get("filament"), "predicted_s": m["total_s"], "predicted_g": m["grams"]})

    def prints_view(self) -> dict:
        return {"prints": sorted(self.prints.items, key=lambda p: -p["created"]),
                "calibration": self.prints.calibration(), "issues": ISSUES, "outcomes": OUTCOMES,
                "printer": self.project.print_settings.get("printer_settings_id")}


def _thumbnail_name(data_or_path, plate: int, small: bool = False) -> str | None:
    """The plate picture the slicer saved in the project, if any."""
    src = io.BytesIO(data_or_path) if isinstance(data_or_path, bytes) else data_or_path
    try:
        with zipfile.ZipFile(src) as z:
            names = set(z.namelist())
    except (OSError, zipfile.BadZipFile):
        return None
    order = [f"Metadata/plate_{plate}_small.png", f"Metadata/plate_{plate}.png"]
    for name in (order if small else order[::-1]):
        if name in names:
            return name
    return None


def _read_thumbnail(data_or_path, name: str | None) -> bytes | None:
    """The picture's bytes, or None when there is none or it's larger than any plate picture.

    A zip entry says nothing reliable about its size until it's unpacked: a 300 kB file can hold
    a "picture" of 300 MB, which the home page would ask for on every visit. So only
    MAX_THUMBNAIL bytes are ever unpacked."""
    if name is None:
        return None
    src = io.BytesIO(data_or_path) if isinstance(data_or_path, bytes) else data_or_path
    try:
        with zipfile.ZipFile(src) as z, z.open(name) as f:
            picture = f.read(MAX_THUMBNAIL + 1)
    except (OSError, KeyError, ValueError, EOFError, RuntimeError, NotImplementedError,
            zipfile.BadZipFile, zlib.error):
        return None  # a damaged or unreadable entry is no picture
    return picture if len(picture) <= MAX_THUMBNAIL else None


# ---- native dialogs ------------------------------------------------------------------

def _osascript(lines: list[str], args: list[str]) -> str | None:
    """Run an AppleScript dialog. Returns its result, or None if the user cancelled."""
    if not paths.MAC:
        raise ProjectError("file dialogs need macOS; paste the file's path or drop the file instead")
    try:
        proc = subprocess.run(paths.osascript_command(lines, args), capture_output=True, text=True, timeout=900)
    except FileNotFoundError as e:
        raise ProjectError("the file dialog needs macOS (osascript); paste the file's path instead") from e
    except subprocess.TimeoutExpired as e:
        raise ProjectError("the file dialog was left open too long") from e
    if proc.returncode != 0:
        if "-128" in proc.stderr:  # "User canceled."
            return None
        raise ProjectError(f"the file dialog failed: {proc.stderr.strip()}")
    return proc.stdout.strip() or None


def choose_project(start_dir: Path) -> str | None:
    return _osascript([
        "on run argv",
        "activate",
        'return POSIX path of (choose file with prompt "Open a Bambu Studio or Snapmaker Orca project" '
        'of type {"com.bambulab.3mf", "3mf"} default location (POSIX file (item 1 of argv) as alias))',
        "end run",
    ], [str(start_dir)])


def choose_save_path(start_dir: Path, name: str, prompt: str = "Save this variant as") -> str | None:
    return _osascript([
        "on run argv",
        "activate",
        'return POSIX path of (choose file name with prompt (item 3 of argv) '
        "default name (item 2 of argv) default location (POSIX file (item 1 of argv) as alias))",
        "end run",
    ], [str(start_dir), name, prompt])


# ---- open projects -------------------------------------------------------------------

def _clean_path(text: str) -> Path:
    """A path as pasted: quotes from 'Copy as Pathname', backslashes from a Terminal drag, ~."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1]
    path = Path(os.path.expanduser(text))
    if not path.exists() and "\\" in text:
        path = Path(os.path.expanduser(re.sub(r"\\(.)", r"\1", text)))
    return path


class Hub:
    """The projects the app knows about, the ones that are open, and the one worker that slices for all."""

    def __init__(self, start_worker: bool = True):
        self.apps: dict[str, App] = {}
        self.lock = threading.RLock()
        self.dialog = threading.Lock()  # one native dialog at a time
        self._tick_errors: dict[tuple, str] = {}  # the last failure logged per project and step
        self.quit = None  # set by make_server()
        self.stopping = False
        self.worker = Worker(self)
        from .calibration import Calibrations
        self.calibrations = Calibrations(DATA / "calibration.json")  # test prints, for every project
        if start_worker:
            self.worker.start()
            threading.Thread(target=self._tick, daemon=True).start()

    def _tick(self) -> None:
        """Advance optimizations and color plans (measure, then combine) without anyone watching the page."""
        while not self.stopping:
            self.tick_once()
            time.sleep(2)

    def tick_once(self) -> None:
        """One round over the open projects. Each step runs on its own: one that fails must not keep
        the others, or the next project, from advancing (a color plan stood still behind a failing
        optimization of the same project)."""
        for app in list(self.apps.values()):
            if not app.ready:
                continue  # still reading its file
            for what, step in (("checking the slicer's version", lambda: app.sync_version()),
                               ("advancing its optimizations", lambda: app.optimizations.tick()),
                               ("advancing its color plans", lambda: app.colorplans.tick())):
                try:
                    step()
                    self._tick_errors.pop((app.id, what), None)
                except Exception as e:
                    # logged when it starts and when it changes, not every two seconds
                    if self._tick_errors.get((app.id, what)) != repr(e):
                        self._tick_errors[(app.id, what)] = repr(e)
                        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {app.path.name}: {what} failed:\n"
                              f"{traceback.format_exc()}", file=sys.stderr, flush=True)

    # -- project metadata (DATA/projects/<id>/project.json) --

    def meta(self, pid: str) -> dict:
        return stores.read_json(DATA / "projects" / pid / "project.json", {}, "project record")

    def _write_meta(self, pid: str, **fields) -> None:
        stores.write_json(DATA / "projects" / pid / "project.json", {**self.meta(pid), **fields})

    # -- opening --

    def open(self, path, *, name: str | None = None, uploaded: bool = False) -> App:
        path = _clean_path(str(path)) if not isinstance(path, Path) else path
        if not path.exists():
            raise ProjectError(f"no file at {path}")
        if path.is_dir():
            raise ProjectError(f"{path} is a folder; pick a .3mf file")
        if path.suffix.lower() != ".3mf":
            raise ProjectError(f"{path.name} is not a .3mf project")
        path = path.resolve()
        pid = project_id(path)
        with self.lock:
            app = self.apps.get(pid)
            if app is None:
                app = self._create(path)
            elif app.disk_state() == "changed":
                app.load()
            fields = {"path": str(path), "opened": time.time(), "hidden": False}
            if uploaded:
                fields.update(uploaded=True, name=name or path.name)
            self._write_meta(pid, **fields)
        return app

    def get(self, pid: str) -> App:
        """The project with this id, opened if the app knows its file. It may still be reading the
        file (App.ready): another request opened it a moment ago."""
        if not PROJECT_ID.fullmatch(pid or ""):
            raise NotFound("no such project")
        app = self.apps.get(pid)
        if app is not None:
            return app
        meta = self.meta(pid)
        if not isinstance(meta.get("path"), str) or not meta["path"]:
            raise NotFound("this project isn't in the app's list; open the file again")
        if meta.get("hidden"):  # a page left open on it must not bring it, and its slices, back
            raise NotFound("this project was removed from the list; open the file again")
        path = Path(meta["path"])
        if not path.exists():
            raise NotFound(f"{path} was moved or deleted; open it from its new place")
        with self.lock:
            app = self.apps.get(pid)
            if app is None:
                app = self._create(path)
        return app

    def _create(self, path: Path) -> App:
        app = App(self, path)
        self.apps[app.id] = app  # before load(): the worker looks runs up through the hub
        try:
            app.load()
        except BaseException:
            self.apps.pop(app.id, None)
            raise
        return app

    def upload(self, name: str, stream, length: int) -> App:
        """Keep a copy of a dropped file and open it. Whatever goes wrong, no copy stays behind."""
        name = re.sub(r"[\x00-\x1f/]", "_", Path(name or "").name.strip())
        if Path(name).suffix.lower() != ".3mf":  # the name it is kept under: ".3mf" alone has no name
            raise ProjectError(f"{name or 'that file'} is not a .3mf project")
        if length <= 0:
            raise ProjectError("the file is empty")
        if length > MAX_UPLOAD:
            raise ProjectError("the file is larger than 1 GB")
        (DATA / "uploads").mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256()
        fd, tmp_name = tempfile.mkstemp(dir=DATA / "uploads", suffix=".part")
        tmp_path = Path(tmp_name)
        try:
            left = length
            with os.fdopen(fd, "wb") as out:
                while left > 0:
                    chunk = stream.read(min(left, 1 << 20))
                    if not chunk:
                        break
                    h.update(chunk)
                    out.write(chunk)
                    left -= len(chunk)
            if left:
                raise ProjectError("the upload stopped before the whole file arrived")
            try:  # refuse anything that isn't a slicer project before keeping it
                if not isinstance(Project(tmp_path).print_settings, dict):
                    raise ProjectError(f"{name} is not a Bambu Studio or Snapmaker Orca project (its settings can't be read)")
            except ProjectError as e:
                raise ProjectError(str(e).replace(tmp_path.name, name)) from e
            except Exception as e:  # broken XML or JSON inside, a zip Python can't unpack
                raise ProjectError(f"{name} can't be read as a project ({type(e).__name__}: {e})") from e
            dest = DATA / "uploads" / h.hexdigest()[:12] / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            fresh = not dest.exists()  # otherwise the same file was dropped before: same project, same runs
            if fresh:
                os.replace(tmp_path, dest)
        finally:
            tmp_path.unlink(missing_ok=True)
        try:
            return self.open(dest, name=name, uploaded=True)
        except BaseException:
            if fresh:  # it couldn't be opened after all: don't keep what nothing points at
                dest.unlink(missing_ok=True)
                try:
                    dest.parent.rmdir()
                except OSError:
                    pass
            raise

    def pick(self) -> App | None:
        if not self.dialog.acquire(blocking=False):
            raise ProjectError("an Open dialog is already showing")
        try:
            start = next((Path(p["path"]).parent for p in self.recent() if not p.get("uploaded") and p["exists"]),
                         Path.home() / "Downloads")
            if not start.is_dir():
                start = Path.home()
            chosen = choose_project(start)
        finally:
            self.dialog.release()
        return self.open(Path(chosen)) if chosen else None

    def forget(self, pid: str) -> None:
        """Take a project off the home page and stop slicing for it. Its runs and print log stay in
        the data folder; what was still waiting stays queued, and continues when the file is opened again."""
        if not PROJECT_ID.fullmatch(pid or "") or not (DATA / "projects" / pid / "project.json").exists():
            raise NotFound("no such project")
        with self.lock:
            self._write_meta(pid, hidden=True)
            app = self.apps.pop(pid, None)  # the worker skips the runs of a project the hub doesn't have
        if app is not None:
            app.closed = app.runs.closed = True
            current = self.worker.current
            if current and current[0] == pid:
                slicing.stop_all()  # its slice in progress; the worker leaves the run as it is

    # -- views --

    def waiting(self) -> int:
        """Runs waiting or being sliced, over every open project."""
        n = 0
        for app in list(self.apps.values()):
            with app.runs.lock:
                n += sum(1 for r in app.runs.runs.values() if r["status"] in PENDING and r["source_sha"] == app.runs.source_sha)
        return n

    def recent(self) -> list[dict]:
        items = []
        root = DATA / "projects"
        for f in root.glob("*/project.json") if root.exists() else []:
            pid = f.parent.name
            meta = self.meta(pid)
            if not isinstance(meta.get("path"), str) or not meta["path"] or meta.get("hidden"):
                continue
            path = Path(meta["path"])
            app = self.apps.get(pid)
            if app is not None and not app.ready:
                app = None  # still reading its file: listed as not open yet
            item = {"id": pid, "path": str(path), "name": meta.get("name") or path.name,
                    "folder": str(path.parent), "opened": meta.get("opened") or f.stat().st_mtime,
                    "uploaded": bool(meta.get("uploaded")), "exists": path.exists(), "open": app is not None}
            if app is not None:
                runs = app.runs.current()
                item.update(plates=sum(1 for p in app.project.plates if p.object_ids),
                            done=sum(1 for r in runs if r["status"] == "done"),
                            waiting=sum(1 for r in runs if r["status"] in PENDING),
                            disk=app.disk_state())
            items.append(item)
        return sorted(items, key=lambda i: -i["opened"])

    def resume_pending(self) -> list[str]:
        """Open the projects that still had slices waiting when the app last stopped."""
        opened = []
        root = DATA / "projects"
        for f in sorted(root.glob("*/runs.json")) if root.exists() else []:
            pid = f.parent.name
            runs = stores.read_json(f, {}, "list of runs").get("runs")
            if not any(isinstance(r, dict) and r.get("status") in PENDING for r in (runs if isinstance(runs, list) else [])):
                continue
            meta = self.meta(pid)
            if meta.get("hidden"):
                continue  # removed from the list: its slices wait until the file is opened again
            try:
                opened.append(self.get(pid).path.name)
            except Exception as e:
                # The file is gone, isn't a project any more, or one of the project's own records
                # can't be read. Its runs stay as they are; the app starts for every other project.
                what = meta.get("path") if isinstance(meta.get("path"), str) else f"project {pid}"
                why = str(e) if isinstance(e, ProjectError) else f"{type(e).__name__}: {e}"
                print(f"slicer-optimizer: not continuing the slices of {what}: {why}", file=sys.stderr, flush=True)
        return opened

    def thumbnail(self, pid: str) -> bytes | None:
        """The first plate's picture (512 px), from the open project or the file on disk."""
        app = self.apps.get(pid)
        if app is not None and app.ready:
            first = next((p.index for p in app.project.plates if p.object_ids), 1)
            return app.thumbnail(first, small=False)
        path = self.meta(pid).get("path")  # not open, or still reading its file: from the file itself
        path = Path(path) if isinstance(path, str) and path else None
        if path is None or not path.is_file():
            return None
        for plate in range(1, 9):
            name = _thumbnail_name(path, plate, small=False)
            if name:
                return _read_thumbnail(path, name)
        return None


# ---- what every answer carries ---------------------------------------------------------

# The pages show names and values from project files that come from anywhere. These keep a
# page that slipped something through from doing much with it: no framing by another site,
# no guessing a file's type, no address of this app sent along anywhere.
SECURITY_HEADERS = (("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                    ("Referrer-Policy", "no-referrer"))
_IMPORT_MAP = re.compile(rb"""<script\b[^>]*\btype\s*=\s*["']?importmap["']?[^>]*>(.*?)</script\s*>""", re.S | re.I)
_csp: tuple | None = None  # (index.html's time and size, the policy made for it)


def content_security_policy() -> str:
    """Everything from the app itself (three.js and the fonts are bundled in web/vendor), plus
    the one inline block the project page has: its import map, allowed by its hash. The hash is read from web/index.html
    as it is on disk now (the pages are served from disk, so they can change under a running app)."""
    global _csp
    page = WEB / "index.html"
    try:
        st = page.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if _csp is None or _csp[0] != key:
        inline = ""
        try:
            found = _IMPORT_MAP.search(page.read_bytes()) if key else None
        except OSError:
            found = None
        if found:
            # a browser reads line ends as \n before it hashes the block
            text = found.group(1).replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            inline = f" 'sha256-{base64.b64encode(hashlib.sha256(text).digest()).decode()}'"
        _csp = (key, "; ".join([
            "default-src 'self'",
            f"script-src 'self'{inline}",
            "style-src 'self'",
            "style-src-attr 'unsafe-inline'",
            "font-src 'self'",
            "img-src 'self' data: blob:",
            "connect-src 'self'",
            "object-src 'none'",
            "base-uri 'none'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        ]))
    return _csp[1]


class Handler(BaseHTTPRequestHandler):
    hub: Hub = None  # set by serve()

    def log_message(self, fmt, *args):  # quiet unless SLICER_OPT_LOG_REQUESTS=1 (for debugging)
        if os.environ.get("SLICER_OPT_LOG_REQUESTS"):
            print(f"{time.strftime('%H:%M:%S')} {self.headers.get('User-Agent', '-')[:60]!r} {fmt % args}", flush=True)

    def end_headers(self):
        # on every answer, the ones http.server writes itself (501 for a method it doesn't know) included
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        self.send_header("Content-Security-Policy", content_security_policy())
        super().end_headers()

    def _send(self, code: int, body: bytes, ctype: str, cache: str = "no-store") -> None:
        if ctype.startswith("text/") and "charset" not in ctype:
            ctype += "; charset=utf-8"  # the pages are UTF-8; without it a browser guesses
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _error(self, code: int, message: str) -> None:
        self._json({"error": message}, code)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n and (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            # a text/plain body needs no CORS preflight, so another site's page could send one
            raise WrongMediaType("send the request body as application/json")
        if not 0 <= n <= MAX_BODY:
            raise ProjectError("the request body is too large" if n > 0 else "the request's Content-Length is negative")
        body = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(body, dict):
            raise ProjectError("send the request body as a JSON object")
        return body

    def _foreign(self, method: str) -> str | None:
        """Why a request can't be from this app's own pages or tools, if it can't.

        The Host check stops DNS rebinding (another site's name pointed at 127.0.0.1);
        the Origin check stops another site's page posting here. Tools such as
        `slicer-opt open` send no Origin.
        """
        port = self.server.server_address[1]
        ours = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        if (self.headers.get("Host") or "").lower() not in ours:
            return "this app only answers at 127.0.0.1 or localhost"
        origin = self.headers.get("Origin")
        if method != "GET" and origin is not None and origin.lower() not in {f"http://{h}" for h in ours}:
            return "requests from other sites are refused"
        return None

    def _handle(self, method: str) -> None:
        try:
            why = self._foreign(method)
            if why:
                return self._error(403, why)
            self._route(method)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # the client hung up (closed tab, timed-out check): nothing to answer
        except NotFound as e:
            self._error(404, str(e))
        except WrongMediaType as e:
            self._error(415, str(e))
        except (ProjectError, ValueError, KeyError, FileNotFoundError, slicing.SliceError) as e:
            self._error(400, str(e))
        except Exception as e:
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {method} {self.path} failed:\n{traceback.format_exc()}",
                  file=sys.stderr, flush=True)  # the app log under `slicer-opt open`
            self._error(500, f"{type(e).__name__}: {e}")

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_DELETE(self):
        self._handle("DELETE")

    def _route(self, method: str) -> None:
        hub = self.hub
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
        qs = {k: v[0] for k, v in parse_qs(url.query).items()}

        if method == "GET" and (not parts or parts == ["index.html"]):
            return self._static("home.html")
        if not parts:
            return self._error(404, "not found")
        if method == "GET" and parts[0] == "p" and len(parts) == 2:
            return self._static("index.html")  # the project page; it reads its id from the URL
        if method == "GET" and parts[0] == "web":
            return self._static("/".join(parts[1:]))
        if method == "GET" and parts == ["favicon.ico"]:
            return self._static("icon.svg")
        if parts[0] != "api":
            return self._error(404, "not found")
        route = parts[1:]

        if route == ["health"] and method == "GET":
            # code: what the launcher compares with the code on disk; package: where that code is, so a
            # launcher of another copy of the tool leaves this app alone; busy: slices waiting or
            # running, which a restart would stop (they start again from zero)
            return self._json({"app": "slicer-optimizer", "version": __version__, "pid": os.getpid(),
                               "code": CODE, "package": str(PACKAGE.resolve()), "busy": hub.waiting()})
        if route == ["quit"] and method == "POST":
            self._json({"quitting": True, "stopped_waiting": hub.waiting()})
            if hub.quit:
                threading.Thread(target=hub.quit, daemon=True).start()
            return None
        if route[:1] == ["projects"]:
            return self._projects(method, route[1:])
        if len(route) >= 2 and route[0] == "p":
            app = hub.get(route[1])
            if not app.ready:  # another request opened it and its file is still being read; the page asks again
                return self._error(503, "the project is still opening")
            return self._project(app, method, route[2:], qs)
        return self._error(404, "unknown API route")

    def _projects(self, method: str, route: list[str]) -> None:
        hub = self.hub
        if not route and method == "GET":
            found = [{"id": x.id, "name": x.name, "version": x.version(), "installed": x.installed(),
                      "cli": str(x.cli()), "hint": x.setup_hint()} for x in slicers.ALL]
            return self._json({"projects": hub.recent(), "waiting": hub.waiting(), "home": str(Path.home()),
                               "slicers": found, "setup_hint": paths.setup_hint(), "dialogs": paths.MAC,
                               "stale": stale_code()})
        if not route and method == "POST":
            app = hub.open(str(self._body().get("path") or ""))
            return self._json({"id": app.id, "name": app.path.name})
        if route == ["pick"] and method == "POST":
            app = hub.pick()
            return self._json({"id": app.id, "name": app.path.name} if app else {"cancelled": True})
        if route == ["upload"] and method == "POST":
            name = unquote(self.headers.get("X-Filename") or "")
            app = hub.upload(name, self.rfile, int(self.headers.get("Content-Length") or 0))
            return self._json({"id": app.id, "name": name})
        if len(route) == 2 and route[1] == "thumbnail" and method == "GET":
            png = hub.thumbnail(route[0]) if PROJECT_ID.fullmatch(route[0]) else None
            return self._send(200, png, "image/png", "max-age=60") if png else self._error(404, "no picture")
        if len(route) == 1 and method == "DELETE":
            hub.forget(route[0])
            return self._json({"projects": hub.recent()})
        return self._error(404, "unknown API route")

    def _project(self, app: App, method: str, route: list[str], qs: dict) -> None:
        if route == ["project"] and method == "GET":
            return self._json(app.project_info())
        if route == ["reload"] and method == "POST":
            app.load()
            return self._json(app.project_info())
        if len(route) == 2 and route[0] == "thumbnail" and method == "GET":
            png = app.thumbnail(int(route[1]), small=qs.get("size") == "small")
            return self._send(200, png, "image/png", "max-age=60") if png else self._error(404, "no picture")
        if route == ["settings"] and method == "GET":
            return self._json(settings.picker(app.project, int(qs.get("plate", "1"))))
        if route == ["keys"] and method == "GET":
            return self._json(app.keys(qs.get("q", ""), int(qs["plate"]) if qs.get("plate") else None))
        if route == ["runs"] and method == "GET":
            return self._json(app.runs_view())
        if route == ["remeasure"] and method == "POST":
            app.remeasure()
            return self._json(app.runs_view())
        if route == ["runs"] and method == "POST":
            body = self._body()
            plate = int(body["plate"])
            if not app.project.plate(plate).object_ids:
                raise ProjectError(f"plate {plate} is empty: nothing to slice")
            changes = []
            for c in body.get("changes", []):
                key = str(c["key"]).strip()
                if not app.project.has_key(key):
                    raise ProjectError(f"unknown setting {key!r}")
                obj = c.get("object_id")
                if obj is not None:
                    app.project.object(str(obj))
                value = None if c.get("value") is None else settings.check_value(key, str(c["value"]))
                changes.append({"key": key, "value": value, "object_id": None if obj is None else str(obj)})
            if body.get("scope") == "plate" and changes:
                expanded = []
                for c in changes:
                    for o in app.project.objects_on_plate(plate):
                        expanded.append({**c, "object_id": o.id})
                changes = expanded
            run = app.runs.add(plate, changes, body.get("label"), "trial" if changes else "baseline")
            if run.get("kind") == "search" and not run.get("pinned"):
                app.runs.update(run["id"], pinned=True)  # a search already sliced it: show it, you asked for it
            if app.needs_slice(run):
                app.enqueue(run["id"])
            return self._json(app.run_view(run))
        if len(route) >= 2 and route[0] == "runs":
            run = app.runs.runs.get(route[1])
            if run is None:
                return self._error(404, "no such run")
            if len(route) == 2 and method == "DELETE":
                with app.runs.lock:
                    app.runs.runs.pop(run["id"], None)
                    app.runs.save()
                return self._json({"deleted": run["id"]})
            if len(route) == 2 and method == "GET":
                return self._json(app.run_view(run))
            if route[2:] == ["retry"] and method == "POST":
                if run["source_sha"] != app.runs.source_sha:
                    raise ProjectError("this run is from an earlier version of the file")
                app.enqueue(run["id"])
                return self._json(app.run_view(run))
            if route[2:] == ["pin"] and method == "POST":
                app.runs.update(run["id"], pinned=bool(self._body().get("pinned", True)))
                return self._json(app.run_view(run))
            if run.get("status") != "done":
                return self._error(409, f"run is {run.get('status')}")
            folder = Path(run["folder"])
            if route[2:] == ["analysis"]:
                return self._json(layers.load_or_build(folder, run["plate"]))
            if len(route) == 4 and route[2] == "layer":
                analysis = layers.load_or_build(folder, run["plate"])
                index = int(route[3])
                if not 0 <= index < len(analysis["layers"]):  # -1 would read as the last layer
                    return self._error(404, "no such layer")
                return self._send(200, layers.layer_blob(folder, run["plate"], analysis, index),
                                  "application/octet-stream")
            if route[2:] == ["section"]:
                from . import section
                analysis = layers.load_or_build(folder, run["plate"])
                key = (run["id"], qs.get("axis", "x"), round(float(qs["at"]), 3))
                cached = app.sections.get(key)
                if cached is None:
                    cached = section.cut(folder, run["plate"], analysis, key[1], key[2])
                    app.sections[key] = cached
                    if len(app.sections) > 24:
                        app.sections.pop(next(iter(app.sections)))
                return self._json(cached)
            if route[2:] == ["bundle"]:
                analysis = layers.load_or_build(folder, run["plate"])
                return self._send(200, layers.bundle_blob(folder, run["plate"], analysis), "application/octet-stream")
            if route[2:] == ["save"] and method == "POST":
                body = self._body()
                if body.get("dialog"):
                    return self._save_with_dialog(app, run)
                return self._json(app.save_run(run, body["path"], bool(body.get("overwrite"))))
        if route[:1] == ["prints"]:
            if method == "GET":
                return self._json(app.prints_view())
            if method == "POST":
                app.log_print(self._body())
                return self._json(app.prints_view())
            if method == "DELETE" and len(route) == 2:
                app.prints.remove(route[1])
                return self._json(app.prints_view())
        handler = app.extensions.get(f"{method} {route[0]}" if route else "")
        if handler is not None:
            return handler(self, route, qs)
        return self._error(404, "unknown API route")

    def _save_with_dialog(self, app: App, run: dict) -> None:
        hub = self.hub
        if not hub.dialog.acquire(blocking=False):
            raise ProjectError("a file dialog is already showing")
        try:
            info_dir = Path(app.project_info()["save_dir"])
            chosen = choose_save_path(info_dir if info_dir.is_dir() else Path.home(), app.suggested_name(run))
        finally:
            hub.dialog.release()
        if not chosen:
            return self._json({"cancelled": True})
        # The Save dialog has already asked about replacing an existing file.
        return self._json(app.save_run(run, chosen, overwrite=True))

    def _static(self, rel: str) -> None:
        root = WEB.resolve()
        path = (root / rel).resolve()
        if not str(path).startswith(str(root) + os.sep):
            return self._error(403, "forbidden")
        if not path.is_file():
            return self._error(404, "not found")
        ctype = {".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css",
                 ".woff2": "font/woff2"}.get(path.suffix) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self._send(200, path.read_bytes(), ctype)


class _Server(ThreadingHTTPServer):
    # Listen backlog. The default 5 makes the kernel reset connections when the project page
    # asks for its 13 module files at once (HTTP/1.0: one connection each), and a page that
    # loses a module loses a tab or never starts. macOS caps it at kern.ipc.somaxconn, 128.
    request_queue_size = 128


def make_server(port: int = 8765, host: str = "127.0.0.1", start_worker: bool = True) -> tuple[ThreadingHTTPServer, Hub]:
    hub = Hub(start_worker=start_worker)

    class BoundHandler(Handler):
        pass

    BoundHandler.hub = hub
    httpd = _Server((host, port), BoundHandler)

    def quit():
        hub.stopping = True
        httpd.shutdown()

    hub.quit = quit
    return httpd, hub


def running_instance() -> dict | None:
    """The app already serving this data folder ({"pid", "port"}), if any."""
    lock = DATA / "server.lock"
    try:
        fd = os.open(lock, os.O_RDONLY)
    except OSError:
        return None
    try:
        if not paths.try_lock(fd, exclusive=False):
            try:
                return json.loads(lock.read_text())
            except (OSError, ValueError):
                return {}
    finally:
        os.close(fd)
    return None  # nobody holds the lock: a stale file from an app that stopped


def referenced_slices() -> set[str]:
    """Names of the cache folders that runs point at, over every project in the data folder
    (runs of earlier file versions and of other slicer versions included)."""
    names = set()
    root = DATA / "projects"
    for f in root.glob("*/runs.json") if root.exists() else []:
        runs = stores.read_json(f, {}, "list of runs").get("runs")
        names.update(Path(r["folder"]).name for r in (runs if isinstance(runs, list) else [])
                     if isinstance(r, dict) and isinstance(r.get("folder"), str) and r["folder"])
    return names


def _take_lock(port: int):
    """One app per data folder: two would both slice the same queued runs."""
    DATA.mkdir(parents=True, exist_ok=True)
    fd = os.open(DATA / "server.lock", os.O_RDWR | os.O_CREAT, 0o644)
    if not paths.try_lock(fd):
        os.close(fd)
        other = running_instance() or {}
        raise ProjectError(f"the app is already running (port {other.get('port', '?')}, process {other.get('pid', '?')}); "
                           "use slicer-opt open, or press Quit in it first") from None
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, json.dumps({"pid": os.getpid(), "port": port}).encode())
    return fd  # held open (and locked) until the process exits


def serve(project_path: Path | None = None, port: int = 8765, host: str = "127.0.0.1") -> None:
    lock = _take_lock(port)
    slicing.cleanup_work_dirs()
    try:
        httpd, hub = make_server(port, host)
    except OSError as e:
        if e.errno == 48:  # EADDRINUSE on macOS
            raise ProjectError(f"port {port} is in use: the app may already be running "
                               f"(slicer-opt open), or pick another with --port") from e
        raise
    url = f"http://{host}:{httpd.server_address[1]}"

    def terminate(signum, frame):
        raise KeyboardInterrupt  # `kill`, Activity Monitor's Quit: leave like Ctrl-C, through the cleanup below

    previous = None
    if threading.current_thread() is threading.main_thread():  # only the main thread may set a handler
        previous = signal.signal(signal.SIGTERM, terminate)
    try:
        # From here on a slice may be running (resume_pending starts the worker's queue), so every
        # way out goes through the cleanup: a slicer left behind would slice on for minutes, next
        # to the one the app starts when it's opened again.
        resumed = hub.resume_pending()
        if resumed:
            print(f"slicer-optimizer: continuing slices for {', '.join(resumed)}", flush=True)
        if project_path is not None:
            app = hub.open(project_path)
            print(f"slicer-optimizer: {app.path.name} at {url}/p/{app.id}/", flush=True)
        print(f"slicer-optimizer: {url}  (Ctrl-C or the Quit button to stop)", flush=True)
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        hub.stopping = True
        stopped = slicing.stop_all()
        httpd.server_close()
        os.close(lock)
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
        print("slicer-optimizer: stopped" + (f" (stopped {stopped} slice in progress; it continues next time)"
                                              if stopped else ""), flush=True)
