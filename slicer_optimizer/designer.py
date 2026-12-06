"""The designer's server side: searches over the settings catalog.

A search is a list of candidates; each candidate is an ordinary run (kind
"search"), so slicing, caching, persistence and restart behave like any other
run. Searches themselves are stored next to the runs in searches.json.

Runs are shared: the same changes on the same plate are one run, whoever asks
(two searches, two optimizations, a color measuring plan). So stopping or
deleting one of them takes a waiting slice off the queue only when nothing else
that is still running waits for it (needed_elsewhere); otherwise the other one
would finish with that value "not measured" and recommend from what was left.
"""

from __future__ import annotations

import math
import statistics
import threading
import time
import uuid

from . import search, stores
from .project3mf import ProjectError

MAX_CANDIDATES = 400


def needed_elsewhere(app, searches=(), plan: str | None = None) -> set[str]:
    """The runs that something still running waits for, other than the searches and the color
    plan named: searches that weren't cancelled, the searches of optimizations that are
    neither stopped nor done, and color plans that are still measuring."""
    ids = app.searches.needs(skip=set(searches))
    plans = getattr(app, "colorplans", None)   # registered after the designer
    if plans is not None:
        ids |= plans.needs(skip=plan)
    return ids


def cancel_queued(app, run_id: str, why: str = "") -> bool:
    """Take one waiting slice of a search off the queue. Only a search's own run that is still
    waiting: never one a person asked for (a trial, a pinned run), the current settings or a
    reference."""
    run = app.runs.runs.get(run_id)
    if run and run["status"] == "queued" and run.get("kind") == "search" and not run.get("pinned"):
        app.runs.update(run_id, status="cancelled", **({"error": why} if why else {}))
        return True
    return False


def not_sliced(app, plate: int) -> tuple[str, str] | None:
    """Why the plate's current settings have no numbers to plan from: (what to tell the person,
    kind), or None when they do. The kind says what waiting will do: "wait" (the slice is on its
    way), "stop" (it isn't: the plate is empty, the slice failed or was stopped) or "setup" (the
    slicer isn't installed)."""
    if not app.project.plate(plate).object_ids:
        return f"Plate {plate} is empty: there is nothing to measure.", "stop"
    base = app.baseline(plate)
    if app.usable(base):
        return None
    status = (base or {}).get("status")
    if status == "error":
        return f"The plate's current settings couldn't be sliced: {base.get('error') or 'no reason was given'}", "stop"
    if status == "cancelled":
        return "The slice of the plate's current settings was stopped. Slice it again from the list of runs.", "stop"
    slicer = app.project.slicer
    if not slicer.installed():
        return f"{slicer.name} isn't installed, so nothing can be sliced: {slicer.setup_hint()}.", "setup"
    return "The plate's current settings are still being sliced.", "wait"


def _search_ok(i) -> bool:
    """A stored search with the fields its readers use (a hand-edited file may hold anything)."""
    return (isinstance(i, dict) and isinstance(i.get("id"), str) and isinstance(i.get("plate"), int)
            and isinstance(i.get("candidates"), list) and isinstance(i.get("created"), (int, float))
            and all(isinstance(c, dict) and isinstance(c.get("run_id"), str) and isinstance(c.get("assignment"), dict)
                    for c in i["candidates"]))


def clean_knobs(knobs) -> list[dict]:
    """The settings and values of a request, as text: [{"key", "values": [..]}]."""
    if not isinstance(knobs, list) or not all(isinstance(k, dict) and isinstance(k.get("key"), str)
                                              and isinstance(k.get("values"), list) for k in knobs):
        raise ProjectError("a search takes a list of settings, each with its key and a list of values")
    return [{"key": k["key"].strip(), "values": [str(v).strip() for v in k["values"] if str(v).strip()]} for k in knobs]


class Searches:
    def __init__(self, app):
        self.app = app
        self.file = app.runs.dir / "searches.json"
        self.lock = threading.RLock()
        found = stores.read_json(self.file, {}, "searches").get("searches", [])
        self.items: dict[str, dict] = {i["id"]: i for i in found if _search_ok(i)} if isinstance(found, list) else {}

    def save(self) -> None:
        with self.lock:
            stores.write_json(self.file, {"searches": list(self.items.values())})

    def create(self, plate: int, kind: str, knobs: list[dict], by: str | None = None) -> dict:
        pr = self.app.project
        pr.plate(plate)
        knobs = clean_knobs(knobs)
        search.validate(pr, knobs)
        # counted before anything is built: every setting of the catalog with its own values is
        # 262 million combinations, and a million of them already took 1.5 s and 280 MB to list
        if kind == "sensitivity":
            n = 1 + sum(len(k["values"]) for k in knobs)
        elif kind == "grid":
            n = math.prod(len(k["values"]) for k in knobs)
        else:
            raise ProjectError(f"unknown search kind {kind!r}")
        if n > MAX_CANDIDATES:
            raise ProjectError(f"{n:,} combinations is too many (limit {MAX_CANDIDATES}); "
                               "use fewer values or measure each setting alone first")
        assignments = search.sensitivity(knobs) if kind == "sensitivity" else search.grid(knobs)
        candidates = []
        for a in assignments:
            changes = search.changes_for(pr, plate, a)
            run = self.app.runs.add(plate, changes, None, "search" if changes else "baseline")  # named by its changes
            if self.app.needs_slice(run):
                self.app.enqueue(run["id"], 1)
            candidates.append({"assignment": a, "run_id": run["id"]})
        item = {"id": uuid.uuid4().hex[:10], "plate": plate, "kind": kind, "knobs": knobs,
                "created": time.time(), "candidates": candidates, "source_sha": self.app.runs.source_sha}
        if by:
            item["by"] = by  # the optimization that started it
        with self.lock:
            self.items[item["id"]] = item
            self.save()
        return self.view(item)

    def _sha_of(self, item: dict):
        if item.get("source_sha"):
            return item["source_sha"]
        first = self.app.runs.runs.get(item["candidates"][0]["run_id"]) if item["candidates"] else None
        return first and first["source_sha"]

    def loaded(self, item: dict) -> bool:
        """Whether a search is of the version of the file that's loaded."""
        return self._sha_of(item) == self.app.runs.source_sha

    def needs(self, skip=frozenset()) -> set[str]:
        """The runs that searches still wait for: those of searches of the loaded file that weren't
        cancelled, and whose optimization (if one started them) is neither stopped nor done."""
        owners = getattr(self.app, "optimizations", None)   # registered after the designer
        with self.lock:
            items = list(self.items.values())
        out: set[str] = set()
        for item in items:
            if item["id"] in skip or item.get("cancelled") or not self.loaded(item):
                continue
            if item.get("by"):
                owner = owners.items.get(item["by"]) if owners is not None else None
                if owner is None or owner.get("stopped") or owner.get("stage") == "done":
                    continue
            out.update(c["run_id"] for c in item["candidates"])
        return out

    def stop(self, search_id: str, together=()) -> None:
        """Stop a search: its waiting slices leave the queue, except those something else that is
        still running waits for. `together` are searches stopped in the same breath (an
        optimization's two), which don't keep each other's slices."""
        item = self.items[search_id]
        with self.lock:
            item["cancelled"] = True
            self.save()
        keep = needed_elsewhere(self.app, searches={search_id, *together})
        for c in item["candidates"]:
            if c["run_id"] not in keep:
                cancel_queued(self.app, c["run_id"])

    def cancel(self, search_id: str, together=()) -> dict:
        self.stop(search_id, together)
        return self.view(self.items[search_id])

    def resume(self, search_id: str) -> dict:
        item = self.items[search_id]
        with self.lock:
            if item.pop("cancelled", None):
                self.save()
        for c in item["candidates"]:
            run = self.app.runs.runs.get(c["run_id"])
            if run and run["status"] in ("cancelled", "error"):
                self.app.enqueue(run["id"], 1)
        return self.view(item)

    def remove(self, search_id: str, together=()) -> None:
        """Stop a search and forget it; its runs stay, like any others."""
        if search_id in self.items:
            self.stop(search_id, together)
            with self.lock:
                self.items.pop(search_id, None)
                self.save()

    def remeasure(self, search_id: str) -> int:
        """Slice again the candidates another Bambu Studio measured: one search compares one version."""
        n = 0
        for c in self.items[search_id]["candidates"]:
            run = self.app.runs.runs.get(c["run_id"])
            if run and run["status"] == "done" and not self.app.runs.measured_now(run):
                self.app.enqueue(run["id"], 1)
                n += 1
        return n

    def current(self) -> list[dict]:
        """Searches of the loaded version of the file, newest first."""
        with self.lock:
            items = [i for i in self.items.values() if self.loaded(i)]
        return sorted(items, key=lambda i: -i["created"])

    def view(self, item: dict) -> dict:
        runs = self.app.runs.runs
        bases = self.app.baselines()
        cands, walls = [], []
        counts = {"done": 0, "queued": 0, "error": 0, "cancelled": 0, "active": 0, "other_version": 0}
        for c in item["candidates"]:
            run = runs.get(c["run_id"]) or {"status": "missing"}
            status = run.get("status")
            if status == "done" and not self.app.runs.measured_now(run):
                status = "other_version"  # hidden with the run list's other-version runs; never on the front
            if status in ("slicing", "analysing"):
                counts["active"] += 1
            elif status in counts:
                counts[status] += 1
            m = run.get("metrics") or {}
            if status == "done" and m.get("samples") and m.get("wall_s"):
                walls.append(m["wall_s"])
            cands.append({"assignment": c["assignment"], "run_id": c["run_id"], "status": status,
                          "label": run.get("label"),
                          "goals": self.app.goals_of(run, bases.get(run.get("plate"))) if run.get("goals") else None,
                          "error": run.get("error"), "pinned": run.get("pinned", False)})
        remaining = counts["queued"] + counts["active"]
        per = statistics.median(walls) if walls else None
        return {**{k: v for k, v in item.items() if k != "candidates"}, "candidates": cands,
                "counts": counts, "total": len(cands), "eta_s": per * remaining if per else None}


def register(app) -> None:
    store = Searches(app)
    app.searches = store

    def get_catalog(h, route, qs):
        plate = int(qs.get("plate", "1"))
        h._json({"knobs": search.catalog_for(app.project, plate), "goals": search.GOALS})

    def of_this_file(search_id):
        """A search by id, when it is of the loaded file: an earlier version's runs would be
        scored against this version's current settings. (None, why) otherwise."""
        item = store.items.get(search_id)
        if item is None:
            return None, "no such search"
        if not store.loaded(item):
            return None, "this search belongs to an earlier version of the file"
        return item, ""

    def get_searches(h, route, qs):
        if len(route) > 1:
            item, why = of_this_file(route[1])
            return h._json(store.view(item)) if item else h._error(404, why)
        items = [store.view(i) for i in store.current()]
        if qs.get("plate"):
            items = [i for i in items if i["plate"] == int(qs["plate"])]
        h._json({"searches": items})

    def post_searches(h, route, qs):
        if len(route) == 3 and route[2] in ("cancel", "resume"):
            item, why = of_this_file(route[1])
            if item is None:
                return h._error(404, why)
            return h._json(store.cancel(route[1]) if route[2] == "cancel" else store.resume(route[1]))
        body = h._body()
        h._json(store.create(int(body["plate"]), body.get("kind", "grid"), body.get("knobs", [])))

    def delete_searches(h, route, qs):
        if len(route) < 2 or route[1] not in store.items:
            return h._error(404, "no such search")
        store.remove(route[1])
        h._json({"deleted": route[1]})

    app.extensions.update({"GET catalog": get_catalog, "GET searches": get_searches,
                           "POST searches": post_searches, "DELETE searches": delete_searches})
