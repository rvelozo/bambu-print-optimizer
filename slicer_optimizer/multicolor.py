"""Server side of the Colors tab: multi-color painted plates, measured and limited by test prints.

What the plate is made of comes from its paint (paint.py), read once per version of
the file in a background thread. Where its plastic goes comes from each run's analysis
(layers.py "filaments"). The adjustments are catalog.json's color_knobs.

Measuring is staged rather than a full grid: color depth, core filament and prime volume
act on different plastic (the part's walls, the core, the tower), so their savings add
up closely, and a slice of a large painted model takes minutes. The plan:

1. measure: each value of each adjustment on its own (a core filament at a color depth,
   since it only matters then);
2. combine: one slice of the best values a test print has shown to look right, and one
   of the best values whatever the tests say (what more tests could save);
3. done: the first is the recommendation, the second the alternative.

A value counts as shown to look right when calibration.py has a good record for it on
this printer with these filaments; deterministic limits (the filaments' minimal purge)
leave a value out with the reason. Every number is from a real slice.
"""

from __future__ import annotations

import threading
import time
import traceback
import uuid
import json

from . import calibration, paint, search, slicing, testplate
from .project3mf import BASE_FILAMENT, ProjectError

KNOBS = search.COLOR_KNOBS
# the color settings a slicer lets an object set for itself
OBJECT_KEYS = ("mmu_segmented_region_max_width", "mmu_segmented_region_interlocking_depth")


def _first(settings: dict, key: str, default: float) -> float:
    v = settings.get(key)
    if isinstance(v, list):
        v = v[0] if v else None
    try:
        return float(str(v).split(",")[0])
    except (TypeError, ValueError):
        return default


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---- paint, in the background --------------------------------------------------------------

class PaintReader:
    """Reads the loaded file's paint per plate, in the background, once per version of the file."""

    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.state: dict[tuple[str, int], dict] = {}

    def get(self, plate: int) -> dict:
        app = self.app
        sha = app.runs.source_sha
        key = (sha, plate)
        with self.lock:
            st = self.state.get(key)
            if st is None:
                st = self.state[key] = {"status": "reading"}
                threading.Thread(target=self._read, args=(key, app.project), daemon=True,
                                 name=f"paint-{app.id}-{plate}").start()
            return dict(st)

    def result(self, plate: int) -> dict | None:
        st = self.get(plate)
        return st.get("result") if st["status"] == "done" else None

    def _read(self, key: tuple[str, int], project) -> None:
        sha, plate = key
        ps = project.print_settings
        lh, first = _first(ps, "layer_height", 0.2), _first(ps, "initial_layer_print_height", 0.0) or None
        try:
            result = paint.cached(slicing.CACHE / "paint", sha, plate,
                                  lambda: paint.examine(project.source_bytes(), plate, lh, first))
            st = {"status": "done", "result": result}
        except (paint.PaintError, ProjectError, KeyError, ValueError) as e:
            st = {"status": "error", "error": f"The model's paint couldn't be read: {e}"}
        except Exception as e:  # noqa: BLE001 - shown on the page, logged for the developer
            traceback.print_exc()
            st = {"status": "error", "error": f"The model's paint couldn't be read: {e}"}
        with self.lock:
            self.state[key] = st


# ---- what to measure (pure) ----------------------------------------------------------------

def context(project, plate: int, paint_result: dict | None, base_metrics: dict | None) -> dict:
    """What planning needs to know about the plate, from the project, its paint and its baseline."""
    ps = project.print_settings
    names = ps.get("filament_settings_id") or []
    colours = ps.get("filament_colour") or []
    objs = project.objects_on_plate(plate)
    bases = sorted({int(o.extruder or 1) for o in objs})
    painted = [f["slot"] for f in (paint_result or {}).get("by_filament", [])]

    def fid(slot):
        return calibration.filament_id(names[slot - 1] if slot - 1 < len(names) else None,
                                       colours[slot - 1] if slot - 1 < len(colours) else None)

    purge = ps.get("filament_minimal_purge_on_wipe_tower") or []
    used = sorted(set(painted) | set(bases))
    floors = [_num(purge[s - 1]) for s in used if s - 1 < len(purge)]
    # settings an object on the plate sets for itself: changed per object, since a print-wide
    # value wouldn't reach it (a test plate's columns each carry their own color depth)
    per_object = sorted(k for k in KNOBS if k in OBJECT_KEYS and any(project.effective(k, o)[1] != "print-wide" for o in objs))
    current = {k: search._norm(project.active(ps.get(k))) for k in KNOBS if k in ps}
    for k in per_object:
        values = {search._norm(project.active(project.effective(k, o)[0])) for o in objs}
        current[k] = values.pop() if len(values) == 1 else None
    return {
        "plate": plate,
        "printer": ps.get("printer_settings_id") or ps.get("printer_model") or "?",
        "objects": [o.id for o in objs],
        "base": bases[0] if len(bases) == 1 else None,
        "painted": painted,
        "surfaces": [s for s in painted if s not in bases],
        "filament_ids": {s: fid(s) for s in range(1, len(names) + 1)},
        "unpainted_mm2": (paint_result or {}).get("unpainted_mm2"),
        "base_candidates": (paint_result or {}).get("base_candidates") or [],
        "current": current,
        "per_object": per_object,
        "purge_floor": max((f for f in floors if f is not None), default=None),
        "tower": bool(base_metrics and (base_metrics.get("tower_g") or 0) > 0),
        "tool_changes": (base_metrics or {}).get("tool_changes"),
    }


def candidates(ctx: dict, include: set[str] | None = None) -> tuple[list[dict], list[dict]]:
    """Each value of each adjustment worth slicing on its own, and what's left out with why.

    A candidate: {"key", "value", "changes", "with": {key: value} it's measured with}."""
    include = include or set()
    out, skipped = [], []
    painted = len(ctx["painted"]) >= 2 or (ctx["painted"] and ctx["base"] not in ctx["painted"])
    cur = ctx["current"]

    def skip(key, why, value=None):
        skipped.append({"key": key, "label": KNOBS[key]["label"], "value": value, "why": why})

    def pw(key, value):
        if key in ctx.get("per_object", ()):
            return [{"key": key, "value": value, "object_id": oid} for oid in ctx["objects"]]
        return [{"key": key, "value": value, "object_id": None}]

    for key, k in KNOBS.items():
        need = k.get("needs")
        if need in ("@painted", "@depth") and not painted:
            skip(key, "the plate isn't painted in several filaments")
            continue
        if need == "Prime tower" and not ctx["tower"]:
            skip(key, "the plate prints no prime tower")
            continue
        if k.get("off_by_default") and key not in include:
            skip(key, k["off_by_default"])
            continue
        if key == "mmu_segmented_region_max_width":
            values = [v for v in k["values"] if v != cur.get(key)]
            if cur.get(key) != "0":  # limited now, or objects differ: no limit is a candidate too
                values.append("0")
            out += [{"key": key, "value": v, "changes": pw(key, v), "with": {}} for v in values]
        elif key == BASE_FILAMENT:
            if ctx["base"] is None:
                skip(key, "the objects on this plate don't share one filament")
                continue
            if ctx["unpainted_mm2"]:
                skip(key, f"{ctx['unpainted_mm2']:.0f} mm² of the surface isn't painted and would change color")
                continue
            depth = probe_depth(ctx)
            for slot in [s for s in ctx["base_candidates"] if s != ctx["base"]][:1]:
                changes = pw("mmu_segmented_region_max_width", depth) + \
                    [{"key": BASE_FILAMENT, "value": str(slot), "object_id": oid} for oid in ctx["objects"]]
                out.append({"key": key, "value": str(slot), "changes": changes,
                            "with": {"mmu_segmented_region_max_width": depth}})
        elif key == "prime_volume":
            current = _num(cur.get(key))
            floor = ctx.get("purge_floor")
            for v in k["values"]:
                x = _num(v)
                if current is not None and x >= current:
                    continue
                if floor is not None and x < floor:
                    skip(key, f"below the filaments' minimal purge on the tower ({floor:g} mm³), which the slicer uses instead", v)
                    continue
                out.append({"key": key, "value": v, "changes": pw(key, v), "with": {}})
        elif key == "mmu_segmented_region_interlocking_depth":
            depth = probe_depth(ctx)
            for v in k["values"]:
                out.append({"key": key, "value": v, "changes": pw("mmu_segmented_region_max_width", depth) + pw(key, v),
                            "with": {"mmu_segmented_region_max_width": depth}})
        else:
            out += [{"key": key, "value": v, "changes": pw(key, v), "with": {}} for v in k["values"] if v != cur.get(key)]
    return out, skipped


def probe_depth(ctx: dict) -> str:
    """The color depth the core filament and interlocking are measured at: 2 mm, or the
    current depth when the file already limits it."""
    cur = ctx["current"].get("mmu_segmented_region_max_width")
    return cur if cur not in (None, "0") else "2"


def is_proven(key: str, value: str, ctx: dict, records: list[dict], with_: dict | None = None) -> tuple[bool, str]:
    """Whether test prints have shown the value to look right, and if not, what test would."""
    printer = ctx["printer"]
    ids = ctx["filament_ids"]
    if key == "mmu_segmented_region_max_width":
        x = _num(value)
        if not x:
            return True, ""
        surfaces = [ids[s] for s in ctx["surfaces"]]
        base = ids.get(ctx["base"])
        ok = calibration.proven(x, "color_depth", records, printer, surfaces, base)
        return ok, "" if ok else f"needs a test print at {value} mm"
    if key == BASE_FILAMENT:
        depth = _num((with_ or {}).get("mmu_segmented_region_max_width")) or 0
        slot = int(value)
        surfaces = [ids[s] for s in ctx["painted"] if s != slot]
        ok = calibration.proven(depth, "color_depth", records, printer, surfaces, ids.get(slot)) if depth else True
        return ok, "" if ok else f"needs a test print of the colors over filament {slot} at {depth:g} mm"
    if key == "prime_volume":
        x = _num(value)
        surfaces = [ids[s] for s in sorted(set(ctx["painted"]) | ({ctx["base"]} if ctx["base"] else set()))]
        ok = calibration.proven(x, "prime_volume", records, printer, surfaces, None, _num(ctx["current"].get(key)))
        return ok, "" if ok else f"needs a test print at {value} mm³"
    if key == "mmu_segmented_region_interlocking_depth":
        return is_proven("mmu_segmented_region_max_width", value, ctx, records)
    return False, "needs a test print"


def thresholds(base: dict) -> dict:
    """Changes smaller than these are no change: the slicer's repeat noise or 0.2 % of the
    current value for time, 0.1 % (at least 0.05 g) for weight (tree supports move it)."""
    t = base.get("total_s") or 0.0
    g = base.get("grams") or 0.0
    return {"time_s": max(base.get("tolerance_s") or 0.5, 0.002 * t), "grams": max(0.05, 0.001 * g)}


def saving(m: dict, base: dict) -> float:
    """How much better than the current settings: the relative cut in time plus in weight."""
    t0, g0 = base.get("total_s") or 1.0, base.get("grams") or 1.0
    return (t0 - m["total_s"]) / t0 + (g0 - m["grams"]) / g0


def choose(effects: list[dict], proven_only: bool) -> dict[str, dict]:
    """The best value per adjustment: {key: effect} for those that measurably help."""
    best: dict[str, dict] = {}
    for e in effects:
        if not e.get("measured") or not e.get("helps"):
            continue
        if proven_only and not e["proven"]:
            continue
        if e["key"] not in best or e["saving"] > best[e["key"]]["saving"]:
            best[e["key"]] = e
    # the core filament was measured at a color depth: keep it only with that depth chosen too
    core = best.get(BASE_FILAMENT)
    if core:
        depth = best.get("mmu_segmented_region_max_width")
        need = core["with"].get("mmu_segmented_region_max_width")
        alone = next((e for e in effects if e["key"] == "mmu_segmented_region_max_width" and e["value"] == need), None)
        if not depth or depth["value"] != need or not alone or not alone.get("measured") or core["saving"] <= alone["saving"]:
            best.pop(BASE_FILAMENT)
    inter = best.get("mmu_segmented_region_interlocking_depth")
    if inter:
        depth = best.get("mmu_segmented_region_max_width")
        if not depth or depth["value"] != inter["with"].get("mmu_segmented_region_max_width"):
            best.pop("mmu_segmented_region_interlocking_depth")
    return best


def combined_changes(best: dict[str, dict]) -> list[dict]:
    seen, out = set(), []
    for e in best.values():
        for c in e["changes"]:
            k = (c["key"], c.get("object_id"))
            if k not in seen:
                seen.add(k)
                out.append(c)
    return out


# ---- the store ----------------------------------------------------------------------------

class ColorPlans:
    """colorplans.json in the project's folder: measuring plans for multi-color plates."""

    def __init__(self, app):
        self.app = app
        self.path = app.runs.dir / "colorplans.json"
        self.lock = threading.RLock()
        self.items: dict[str, dict] = {}
        if self.path.exists():
            try:
                self.items = {i["id"]: i for i in json.loads(self.path.read_text()).get("plans", [])}
            except ValueError:
                self.items = {}

    def save(self) -> None:
        with self.lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"plans": list(self.items.values())}, indent=1))
            tmp.replace(self.path)

    def current(self, plate: int) -> dict | None:
        sha = self.app.runs.source_sha
        with self.lock:
            mine = [i for i in self.items.values() if i["source_sha"] == sha and i["plate"] == plate]
        return max(mine, key=lambda i: i["created"]) if mine else None

    # -- inputs --

    def records(self) -> list[dict]:
        return self.app.hub.calibrations.for_printer(self.ctx_printer())

    def ctx_printer(self) -> str:
        ps = self.app.project.print_settings
        return ps.get("printer_settings_id") or ps.get("printer_model") or "?"

    def context(self, plate: int) -> dict | None:
        base = self.app.baseline(plate)
        pr = self.app.paint.result(plate)
        if pr is None:
            return None
        return context(self.app.project, plate, pr, (base or {}).get("metrics") if self.app.usable(base) else None)

    def per_slice_s(self, plate: int) -> float | None:
        b = self.app.baseline(plate)
        m = (b or {}).get("metrics") or {}
        if not m.get("wall_s"):
            return None
        return m["wall_s"] + (m.get("analysis_s") or m["wall_s"])

    def preview(self, plate: int, include: set[str]) -> dict:
        base = self.app.baseline(plate)
        if not self.app.usable(base):
            return {"ready": False, "message": "The plate's current settings are still being sliced."}
        ctx = self.context(plate)
        if ctx is None:
            return {"ready": False, "message": "Reading the model's paint."}
        cands, skipped = candidates(ctx, include)
        n = len(cands) + 2
        per = self.per_slice_s(plate)
        return {"ready": True, "candidates": len(cands), "slices_at_most": n, "per_slice_s": per,
                "estimate_s": round(n * per) if per else None, "skipped": skipped}

    # -- lifecycle --

    def create(self, plate: int, include: list[str] | None) -> dict:
        project = self.app.project
        if not project.plate(plate).object_ids:
            raise ProjectError(f"plate {plate} is empty: nothing to measure")
        item = {"id": uuid.uuid4().hex[:10], "plate": plate, "created": time.time(), "stage": "baseline",
                "include": sorted(set(include or []) & set(KNOBS)), "candidates": [], "skipped": [],
                "combine": {}, "source_sha": self.app.runs.source_sha, "stopped": False, "error": None}
        with self.lock:
            # one plan per plate: a new one replaces the last
            for old in [i for i in self.items.values() if i["plate"] == plate and i["source_sha"] == item["source_sha"]]:
                self.items.pop(old["id"])
            self.items[item["id"]] = item
            self.save()
        self.tick()
        return self.view(item)

    def stop(self, pid: str) -> dict:
        item = self.items[pid]
        with self.lock:
            item["stopped"] = True
            for run_id in self._run_ids(item):
                run = self.app.runs.runs.get(run_id)
                if run and run["status"] == "queued":
                    self.app.runs.update(run_id, status="cancelled", error="stopped")
            self.save()
        return self.view(item)

    def resume(self, pid: str) -> dict:
        item = self.items[pid]
        with self.lock:
            item["stopped"] = False
            for run_id in self._run_ids(item):
                run = self.app.runs.runs.get(run_id)
                if run and run["status"] == "cancelled":
                    self.app.enqueue(run_id, 1)
            self.save()
        self.tick()
        return self.view(item)

    def delete(self, pid: str) -> None:
        with self.lock:
            item = self.items.pop(pid, None)
            self.save()
        if item:
            for run_id in self._run_ids(item):
                run = self.app.runs.runs.get(run_id)
                if run and run["status"] == "queued":
                    self.app.runs.update(run_id, status="cancelled", error="plan deleted")

    def _run_ids(self, item: dict) -> list[str]:
        return [c["run_id"] for c in item["candidates"] if c.get("run_id")] + \
               [v for v in item["combine"].values() if v]

    def _records_sig(self) -> str:
        return json.dumps(self.records(), sort_keys=True)

    def _combination(self, item: dict, best: dict[str, dict]) -> str | None:
        """The run of these best values together: queued when it's two or more adjustments,
        the one adjustment's own run otherwise, None when nothing helps."""
        if len(best) >= 2:
            return self._queue(item, combined_changes(best))
        if len(best) == 1:
            return next(iter(best.values()))["run_id"]
        return None

    def _queue(self, item: dict, changes: list[dict]) -> str:
        run = self.app.runs.add(item["plate"], changes, None, "search")
        if self.app.needs_slice(run):
            self.app.enqueue(run["id"], 1)
        return run["id"]

    def tick(self) -> None:
        sha = self.app.runs.source_sha
        for item in list(self.items.values()):
            if item["source_sha"] != sha or item["stopped"] or item.get("error"):
                continue
            if item["stage"] == "done" and item.get("records_sig") == self._records_sig():
                continue
            try:
                self._advance(item)
            except ProjectError as e:
                item["error"] = str(e)
                self.save()

    def _advance(self, item: dict) -> None:
        app = self.app
        plate = item["plate"]
        if item["stage"] == "baseline":
            base = app.baseline(plate)
            if base is None or base.get("status") == "error":
                if base is not None:
                    item["error"] = f"the current settings didn't slice: {base.get('error')}"
                    self.save()
                return
            if not app.usable(base):
                return
            ctx = self.context(plate)
            if ctx is None:
                return
            cands, skipped = candidates(ctx, set(item["include"]))
            for c in cands:
                c["run_id"] = self._queue(item, c["changes"])
            with self.lock:
                item.update(stage="measure", candidates=cands, skipped=skipped)
                self.save()
            return
        if item["stage"] == "measure":
            runs = [app.runs.runs.get(c["run_id"]) for c in item["candidates"]]
            if any(r is not None and r["status"] in ("queued", "slicing", "analysing") for r in runs):
                return
            data = self.data(item)
            sig = self._records_sig()
            combine = {name: self._combination(item, choose(data["effects"], proven_only=(name == "proven")))
                       for name in ("proven", "any")}
            with self.lock:
                item.update(stage="combine", combine=combine, records_sig=sig)
                self.save()
            return
        if item["stage"] == "done":
            # a test result was recorded or removed: what's shown to look right may have changed
            sig = self._records_sig()
            proven = self._combination(item, choose(self.data(item)["effects"], proven_only=True))
            with self.lock:
                item["records_sig"] = sig
                if proven != item["combine"].get("proven"):
                    item["combine"]["proven"] = proven
                    item["stage"] = "combine"
                self.save()
            return
        if item["stage"] == "combine":
            runs = [app.runs.runs.get(r) for r in item["combine"].values() if r]
            if any(r is not None and r["status"] in ("queued", "slicing", "analysing") for r in runs):
                return
            with self.lock:
                item["stage"] = "done"
                self.save()

    # -- what was measured --

    def data(self, item: dict) -> dict:
        app = self.app
        base = app.baseline(item["plate"])
        bm = (base or {}).get("metrics") if app.usable(base) else None
        ctx = self.context(item["plate"])
        records = self.records()
        th = thresholds(bm) if bm else {}
        effects = []
        for c in item["candidates"]:
            run = app.runs.runs.get(c.get("run_id") or "")
            m = (run or {}).get("metrics") if app.usable(run) else None
            ok, why = is_proven(c["key"], c["value"], ctx, records, c["with"]) if ctx else (False, "")
            e = {"key": c["key"], "value": c["value"], "with": c["with"], "changes": c["changes"],
                 "run_id": c.get("run_id"), "status": (run or {}).get("status", "missing"),
                 "error": (run or {}).get("error"), "proven": ok, "why": why, "measured": bool(m and bm)}
            if m and bm:
                d = {"time_s": m["total_s"] - bm["total_s"], "grams": m["grams"] - bm["grams"],
                     "tower_g": (m.get("tower_g") or 0) - (bm.get("tower_g") or 0),
                     "tool_changes": (m.get("tool_changes") or 0) - (bm.get("tool_changes") or 0)}
                e.update(goals={"time_s": m["total_s"], "grams": m["grams"], "tower_g": m.get("tower_g"),
                                "part_g": m.get("part_g"), "support_g": m.get("support_g"),
                                "tool_changes": m.get("tool_changes")},
                         deltas=d, small={k: abs(d[k]) <= th[k] for k in ("time_s", "grams")},
                         saving=saving(m, bm),
                         helps=(d["time_s"] < -th["time_s"] or d["grams"] < -th["grams"])
                         and not (d["time_s"] > th["time_s"] or d["grams"] > th["grams"]))
            effects.append(e)
        return {"base": bm, "base_run": (base or {}).get("id"), "ctx": ctx, "effects": effects, "thresholds": th,
                "records": records}

    def view(self, item: dict | None) -> dict | None:
        if item is None:
            return None
        app = self.app
        data = self.data(item)
        bm = data["base"]

        def summary(run_id):
            run = app.runs.runs.get(run_id or "")
            if not run:
                return None
            m = run.get("metrics") if app.usable(run) else None
            out = {"run_id": run_id, "status": run["status"], "error": run.get("error"),
                   "changes": [{"key": c["key"], "label": KNOBS.get(c["key"], {}).get("label", c["key"]),
                                "value": c.get("value"), "object_id": c.get("object_id")} for c in run["changes"]]}
            if m and bm:
                out["goals"] = {"time_s": m["total_s"], "grams": m["grams"], "tower_g": m.get("tower_g"),
                                "tool_changes": m.get("tool_changes")}
                out["deltas"] = {"time_s": m["total_s"] - bm["total_s"], "grams": m["grams"] - bm["grams"]}
            return out

        runs = [app.runs.runs.get(c.get("run_id") or "") for c in item["candidates"]]
        done = sum(1 for r in runs if r is not None and r["status"] in ("done", "error", "cancelled"))
        comb = [app.runs.runs.get(r) for r in item["combine"].values() if r]
        cdone = sum(1 for r in comb if r is not None and r["status"] in ("done", "error", "cancelled"))
        per = self.per_slice_s(item["plate"]) or 0
        left = (len(runs) - done) + (len(comb) - cdone) + (2 if item["stage"] in ("baseline", "measure") else 0)
        return {
            "id": item["id"], "plate": item["plate"], "stage": item["stage"], "stopped": item["stopped"],
            "error": item.get("error"), "include": item["include"],
            "progress": {"measure": [done, len(runs)], "combine": [cdone, len(comb)],
                         "left_s": round(left * per) if per else None},
            "base_run": data["base_run"], "thresholds": data["thresholds"],
            "effects": [{k: v for k, v in e.items() if k != "changes"} for e in data["effects"]],
            "skipped": item["skipped"],
            "recommendation": summary(item["combine"].get("proven")) if item["stage"] in ("combine", "done") else None,
            "alternative": summary(item["combine"].get("any")) if item["stage"] in ("combine", "done") else None,
        }


def register(app) -> None:
    app.paint = PaintReader(app)
    app.colorplans = ColorPlans(app)

    def get_paint(h, route, qs):
        plate = int(qs.get("plate") or 1)
        app.project.plate(plate)  # raises for an unknown plate
        return h._json(app.paint.get(plate))

    def get_colors(h, route, qs):
        plate = int(qs.get("plate") or 1)
        app.project.plate(plate)
        include = {k for k in (qs.get("include") or "").split(",") if k}
        st = app.paint.get(plate)
        plan = app.colorplans.current(plate)
        return h._json({
            "knobs": {k: {x: v for x, v in KNOBS[k].items()} for k in KNOBS},
            "paint": st, "plan": app.colorplans.view(plan),
            "preview": app.colorplans.preview(plate, include) if plan is None else None,
            "context": app.colorplans.context(plate),
        })

    def post_colors(h, route, qs):
        if len(route) == 1:
            body = h._body()
            return h._json(app.colorplans.create(int(body.get("plate") or 1), list(body.get("include") or [])))
        pid, act = route[1], (route[2] if len(route) > 2 else "")
        if pid not in app.colorplans.items:
            raise KeyError("no such measuring plan")
        if act == "stop":
            return h._json(app.colorplans.stop(pid))
        if act == "resume":
            return h._json(app.colorplans.resume(pid))
        raise KeyError(f"unknown action {act!r}")

    def delete_colors(h, route, qs):
        if len(route) == 2 and route[1] in app.colorplans.items:
            app.colorplans.delete(route[1])
            return h._json({"deleted": route[1]})
        raise KeyError("no such measuring plan")

    def get_calibration(h, route, qs):
        plate = int(qs.get("plate") or 1)
        return h._json(calibration_view(app, plate))

    def post_calibration(h, route, qs):
        body = h._body()
        plate = int(body.get("plate") or 1)
        ctx = app.colorplans.context(plate) or context(app.project, plate, None, None)
        ids = ctx["filament_ids"]
        kind = body.get("kind")
        surface = int(body.get("surface") or 0)
        if surface not in ids:
            raise ValueError("pick the filament the test was about")
        base = int(body["base"]) if body.get("base") else None
        if base is not None and base not in ids:
            raise ValueError("pick the core filament")
        value = _num(body.get("value"))
        if value is None or value < 0:
            raise ValueError("the value must be a number")
        names = app.project.print_settings.get("filament_settings_id") or []
        colours = app.project.print_settings.get("filament_colour") or []
        labels = {"surface": {"name": names[surface - 1] if surface - 1 < len(names) else None,
                              "colour": colours[surface - 1] if surface - 1 < len(colours) else None}}
        if base:
            labels["base"] = {"name": names[base - 1] if base - 1 < len(names) else None,
                              "colour": colours[base - 1] if base - 1 < len(colours) else None}
        rec = app.hub.calibrations.add(kind, ctx["printer"], ids[surface], value, body.get("verdict"),
                                       ids[base] if base else None, str(body.get("note") or "")[:300], labels)
        return h._json(rec)

    def delete_calibration(h, route, qs):
        if len(route) != 2:
            raise KeyError("no such record")
        app.hub.calibrations.remove(route[1])
        return h._json({"deleted": route[1]})

    def post_testplate(h, route, qs):
        """Make the test plate and save it: with the Save dialog, or to body["path"]."""
        from pathlib import Path
        from .server import choose_save_path
        body = h._body()
        plate = int(body.get("plate") or 1)
        made = testplate.for_project(
            app.project, plate, int(body["core"]) if body.get("core") else None,
            [int(s) for s in body.get("surfaces") or []], [int(d) for d in body.get("depths") or testplate.DEPTHS],
            str(body["prime_volume"]) if body.get("prime_volume") else None, app.paint.result(plate))
        name = f"{Path(app.project_info()['name']).stem} - color test.3mf"
        if body.get("dialog"):
            if not h.hub.dialog.acquire(blocking=False):
                raise ProjectError("a file dialog is already showing")
            try:
                start = Path(app.project_info()["save_dir"])
                chosen = choose_save_path(start if start.is_dir() else Path.home(), name, "Save the test plate as")
            finally:
                h.hub.dialog.release()
            if not chosen:
                return h._json({"cancelled": True})
            path = testplate.save(made, chosen, overwrite=True)  # the dialog asked about replacing
        else:
            path = testplate.save(made, body.get("path") or (Path(app.project_info()["save_dir"]) / name),
                                  bool(body.get("overwrite")))
        return h._json({"saved": str(path), "plate": made.describe()})

    app.extensions.update({"GET paint": get_paint, "GET colors": get_colors, "POST colors": post_colors,
                           "DELETE colors": delete_colors, "GET calibration": get_calibration,
                           "POST calibration": post_calibration, "DELETE calibration": delete_calibration,
                           "POST testplate": post_testplate})


def calibration_view(app, plate: int) -> dict:
    """The test prints recorded for this project's printer, and which concern this plate's filaments."""
    ctx = app.colorplans.context(plate) or context(app.project, plate, None, None)
    ids = ctx["filament_ids"]
    by_id = {v: k for k, v in ids.items()}
    records = app.hub.calibrations.for_printer(ctx["printer"])
    for r in records:
        r["surface_slot"] = by_id.get(r["surface"])
        r["base_slot"] = by_id.get(r.get("base")) if r.get("base") else None
    floors = {}
    if ctx["base"] is not None:
        for s in ctx["surfaces"]:
            floors[str(s)] = calibration.floor(records, "color_depth", ctx["printer"], ids[s], ids[ctx["base"]])
    prime = {str(s): calibration.floor(records, "prime_volume", ctx["printer"], ids[s])
             for s in sorted(set(ctx["painted"]) | ({ctx["base"]} if ctx["base"] else set()))}
    return {"printer": ctx["printer"], "records": records, "depth_floors": floors, "prime_floors": prime,
            "base": ctx["base"], "surfaces": ctx["surfaces"],
            "test_plate": {"core": ctx["base"], "surfaces": ctx["surfaces"][:testplate.MAX_SURFACES],
                           "depths": list(testplate.DEPTHS), "zone_mm": testplate.ZONE,
                           "column_mm": [2 * testplate.A, 2 * testplate.B]}}
