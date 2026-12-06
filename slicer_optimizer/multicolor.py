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

What a test has to have shown (is_proven):

- a color depth: every painted color over the filament it is painted on. Each object has
  its own core (a part with a filament of its own too), so a plate of several objects
  needs each color over each core it actually sits on; a test over another core says
  nothing (a skin that hides white can show black);
- a prime volume: every filament the plate prints with, cores included;
- a core filament at a depth: every other painted color over the new core at that depth.

A plan chooses only from what it could measure and judge at that moment, so the choice
is remembered with a signature of what it was made from (the test records, the current
settings' run, each candidate's run and numbers): when any of that changes, the plan
chooses again. It never chooses while something is on its way (the paint still being
read after a restart, the current settings being sliced again, a run of its own
waiting or measured by another slicer version), because "nothing measured" and "nothing
shown" would both read as "nothing to recommend".
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
import traceback
import uuid

from . import calibration, designer, paint, search, slicing, stores, testplate
from .project3mf import BASE_FILAMENT, ProjectError

KNOBS = search.COLOR_KNOBS
DEPTH = "mmu_segmented_region_max_width"
INTER = "mmu_segmented_region_interlocking_depth"
# the color settings a slicer lets an object set for itself
OBJECT_KEYS = (DEPTH, INTER)
PENDING = ("queued", "slicing", "analysing")
_NUMBER = re.compile(r"-?\d+(\.\d+)?\Z")
_WORD = re.compile(r"[a-z][a-z0-9_]{0,39}\Z")


def _first(value, default: float) -> float:
    v = value
    if isinstance(v, list):
        v = v[0] if v else None
    try:
        return float(str(v).split(",")[0])
    except (TypeError, ValueError):
        return default


def _num(v) -> float | None:
    """A finite number, or None: "nan" and "inf" are numbers to float() and to nothing else."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _plain(v) -> str | None:
    """A setting's current value as the plan compares it and the page shows it: a plain
    number, or one of the slicer's own words (rib, rectangle). Anything else is None.
    Project files come from anywhere, and a value is text on the page."""
    return v if isinstance(v, str) and (_NUMBER.match(v) or _WORD.match(v)) else None


def _whole(v, what: str) -> int:
    """A whole number from a request body (3 or "3"), refusing 2.7, true and the rest."""
    if isinstance(v, bool) or not isinstance(v, (int, str)):
        raise ValueError(f"{what} must be a whole number")
    try:
        return int(v)
    except ValueError:
        raise ValueError(f"{what} must be a whole number") from None


# ---- paint, in the background --------------------------------------------------------------

class PaintReader:
    """Reads the loaded file's paint per plate, in the background, once per version of the file."""

    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.state: dict[tuple[str, int], dict] = {}

    def get(self, plate: int) -> dict:
        app = self.app
        with app.lock:   # the file and its hash change together (App.load): never one's paint under the other's name
            sha, project = app.runs.source_sha, app.project
        key = (sha, plate)
        with self.lock:
            st = self.state.get(key)
            if st is None:
                st = self.state[key] = {"status": "reading"}
                threading.Thread(target=self._read, args=(key, project), daemon=True,
                                 name=f"paint-{app.id}-{plate}").start()
            return dict(st)

    def result(self, plate: int) -> dict | None:
        st = self.get(plate)
        return st.get("result") if st["status"] == "done" else None

    def _read(self, key: tuple[str, int], project) -> None:
        sha, plate = key
        # the heights the slicer slices with (a re-basing slicer takes its preset's)
        lh = _first(project.used("layer_height"), 0.2)
        first = _first(project.used("initial_layer_print_height"), 0.0) or None
        try:
            result = paint.cached(slicing.CACHE / "paint", sha, plate,
                                  lambda: paint.examine(project.source_bytes(), plate, lh, first),
                                  extra=f"h{lh:g}-{first or 0:g}")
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
    by_object = (paint_result or {}).get("by_object")
    if by_object is not None:
        # each color with the filament it is painted over, object by object
        pairs = sorted({(s, o["base"]) for o in by_object for s in o["painted"] if s != o["base"]})
        cores = {o["base"] for o in by_object}
    else:
        # no rows per object (no paint read): every color may sit on every core
        pairs = sorted({(s, b) for s in painted for b in bases if s != b})
        cores = set()

    def fid(slot):
        return calibration.filament_id(names[slot - 1] if slot - 1 < len(names) else None,
                                       colours[slot - 1] if slot - 1 < len(colours) else None)

    ids = {s: fid(s) for s in range(1, len(names) + 1)}
    used = sorted(set(painted) | set(bases) | cores)
    purge = project.used("filament_minimal_purge_on_wipe_tower") or []
    floors = [_num(purge[s - 1]) for s in used if 0 < s <= len(purge)] if isinstance(purge, list) else []

    def effective(key, obj):
        value, where = project.effective(key, obj)
        return (project.used(key) if where == "print-wide" else value), where

    # settings an object on the plate sets for itself: changed per object, since a print-wide
    # value wouldn't reach it (a test plate's columns each carry their own color depth)
    per_object = sorted(k for k in KNOBS if k in OBJECT_KEYS and any(effective(k, o)[1] != "print-wide" for o in objs))
    # print-wide values as the slicer slices them (Project.used), kept only when plain
    current = {k: _plain(search._norm(project.active(project.used(k)))) for k in KNOBS if k in ps}
    for k in per_object:
        values = {_plain(search._norm(project.active(effective(k, o)[0]))) for o in objs}
        current[k] = values.pop() if len(values) == 1 else None
    return {
        "plate": plate,
        "printer": ps.get("printer_settings_id") or ps.get("printer_model") or "?",
        "objects": [o.id for o in objs],
        "base": bases[0] if len(bases) == 1 else None,
        "bases": bases,
        "painted": painted,
        "pairs": [list(p) for p in pairs],
        "surfaces": sorted({s for s, _ in pairs}),
        "used": used,
        "missing": [s for s in used if s not in ids],   # painted or assigned, but not a filament of the project
        "filament_ids": ids,
        "unpainted_mm2": (paint_result or {}).get("unpainted_mm2"),
        "base_candidates": (paint_result or {}).get("base_candidates") or [],
        "current": current,
        "per_object": per_object,
        "purge_floor": max((f for f in floors if f is not None), default=None),
        "tower": bool(base_metrics and (base_metrics.get("tower_g") or 0) > 0),
        "tool_changes": (base_metrics or {}).get("tool_changes"),
    }


def pairs(ctx: dict) -> list[tuple[int, int]]:
    """Each painted color with the filament it is painted over: (color, core)."""
    if ctx.get("pairs") is not None:
        return [tuple(p) for p in ctx["pairs"]]
    # a context without them (made by hand): one core under every color, or nothing known
    return [(s, ctx["base"]) for s in ctx.get("surfaces", [])] if ctx.get("base") is not None else []


def used(ctx: dict) -> list[int]:
    """Every filament the plate prints with: the painted colors and the cores."""
    if ctx.get("used") is not None:
        return list(ctx["used"])
    return sorted(set(ctx["painted"]) | ({ctx["base"]} if ctx.get("base") else set()))


def candidates(ctx: dict, include: set[str] | None = None) -> tuple[list[dict], list[dict]]:
    """Each value of each adjustment worth slicing on its own, and what's left out with why.

    A candidate: {"key", "value", "changes", "with": {key: value} it's measured with}."""
    include = include or set()
    out, skipped = [], []
    painted = bool(pairs(ctx))   # some color sits on another filament: there is a skin to limit
    cur = ctx["current"]

    def skip(key, why, value=None):
        skipped.append({"key": key, "label": KNOBS[key]["label"], "value": value, "why": why})

    def pw(key, value):
        if key in ctx.get("per_object", ()):
            return [{"key": key, "value": value, "object_id": oid} for oid in ctx["objects"]]
        return [{"key": key, "value": value, "object_id": None}]

    def at_probe(depth):
        """The change that puts the plate at the probe depth: none when it's there already."""
        return [] if cur.get(DEPTH) == depth else pw(DEPTH, depth)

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
        if key == DEPTH:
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
                changes = at_probe(depth) + \
                    [{"key": BASE_FILAMENT, "value": str(slot), "object_id": oid} for oid in ctx["objects"]]
                out.append({"key": key, "value": str(slot), "changes": changes, "with": {DEPTH: depth}})
        elif key == "prime_volume":
            current = _num(cur.get(key))
            floor = ctx.get("purge_floor")
            for v in k["values"]:
                x = _num(v)
                if x is None or (current is not None and x >= current):
                    continue
                if floor is not None and x < floor:
                    skip(key, f"below the filaments' minimal purge on the tower ({floor:g} mm³), which the slicer uses instead", v)
                    continue
                out.append({"key": key, "value": v, "changes": pw(key, v), "with": {}})
        elif key == INTER:
            depth = probe_depth(ctx)
            for v in k["values"]:
                out.append({"key": key, "value": v, "changes": at_probe(depth) + pw(key, v), "with": {DEPTH: depth}})
        else:
            out += [{"key": key, "value": v, "changes": pw(key, v), "with": {}} for v in k["values"] if v != cur.get(key)]
    return out, skipped


def probe_depth(ctx: dict) -> str:
    """The color depth the core filament and interlocking are measured at: 2 mm, or the
    current depth when the file already limits it (then nothing about the depth changes,
    and what they save is measured against the current settings themselves)."""
    cur = ctx["current"].get(DEPTH)
    return cur if cur not in (None, "0") else "2"


def is_proven(key: str, value: str, ctx: dict, records: list[dict], with_: dict | None = None) -> tuple[bool, str]:
    """Whether test prints have shown the value to look right, and if not, what test would.

    A color depth: every painted color over the core it sits on (pairs), each pair by its
    own record. A prime volume: every filament the plate prints with. A core filament:
    every other painted color over that core at the depth it's measured with."""
    printer = ctx["printer"]
    ids = ctx["filament_ids"]
    unknown = [s for s in (ctx.get("missing") or [])]

    def not_a_filament() -> str:
        return (f"the model uses filament {', '.join(map(str, unknown))}, which this project doesn't have: "
                "no test print can be recorded for it")

    if key == DEPTH:
        x = _num(value)
        if not x:
            return True, ""
        todo = [(s, b) for s, b in pairs(ctx)
                if not calibration.proven(x, "color_depth", records, printer, [ids.get(s)], ids.get(b))]
        if not todo and pairs(ctx):
            return True, ""
        if any(ids.get(s) is None or ids.get(b) is None for s, b in todo):
            return False, not_a_filament()
        if len({b for _, b in pairs(ctx)}) <= 1:
            return False, f"needs a test print at {value} mm"
        what = ", ".join(f"filament {s} over filament {b}" for s, b in todo[:4]) + (" and more" if len(todo) > 4 else "")
        return False, f"needs a test print at {value} mm of {what}"
    if key == BASE_FILAMENT:
        depth = _num((with_ or {}).get(DEPTH)) or 0
        slot = int(value)
        if not depth:
            return True, ""
        over = [s for s in ctx["painted"] if s != slot]
        ok = bool(over) and all(calibration.proven(depth, "color_depth", records, printer, [ids.get(s)], ids.get(slot))
                                for s in over)
        return ok, "" if ok else f"needs a test print of the colors over filament {slot} at {depth:g} mm"
    if key == "prime_volume":
        x = _num(value)
        slots = used(ctx)
        ok = x is not None and calibration.proven(x, "prime_volume", records, printer, [ids.get(s) for s in slots],
                                                  None, _num(ctx["current"].get(key)))
        if not ok and any(ids.get(s) is None for s in slots):
            return False, not_a_filament()
        return ok, "" if ok else f"needs a test print at {value} mm³"
    if key == INTER:
        return is_proven(DEPTH, value, ctx, records)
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


def choose(effects: list[dict], proven_only: bool, current: dict | None = None) -> dict[str, dict]:
    """The best value per adjustment: {key: effect} for those that measurably help.

    `current` is the plate's current values (context()["current"]). The rules:

    - Of each adjustment, the value that saves the most among those that were measured,
      help, and (with proven_only) have been shown to look right.
    - A core filament and interlocking are measured together with a color depth (the
      probe depth, effect["with"]), so they only come with that depth. "That depth alone"
      is the depth's own effect; when the probe depth is the file's own depth it is the
      current settings, a saving of zero.
    - The core and its depth are a pair. The pair is taken when it saves more than its
      depth alone (the owl's white core, 321.57 g at 2 mm, loses to 2 mm alone, 307.00 g)
      and more than the best depth that could be chosen without it. With proven_only the
      pair goes by the core's own proof, every other color over the new core at that
      depth: the depth's test over the current core doesn't count for or against it, since
      that core is no longer under the colors.
    - Interlocking joins when the depth in the combination is the one it was measured
      with and it saves more than that depth alone (measured together they always beat
      the current settings; that is the depth's doing). With proven_only it stays out
      next to a new core: its thin layers were tested over the current one.
    """
    def ok(e):
        return bool(e.get("measured") and e.get("helps") and (e["proven"] or not proven_only))

    best: dict[str, dict] = {}
    for e in effects:
        if ok(e) and e["key"] not in (BASE_FILAMENT, INTER):
            if e["key"] not in best or e["saving"] > best[e["key"]]["saving"]:
                best[e["key"]] = e
    now = (current or {}).get(DEPTH)

    def alone(need):
        """What the probe depth saves on its own, and its effect (None: the file's own depth)."""
        if need is not None and need == now:
            return 0.0, None
        e = next((e for e in effects if e["key"] == DEPTH and e["value"] == need and e.get("measured")), None)
        return (e["saving"], e) if e else (None, None)

    for core in sorted((e for e in effects if e["key"] == BASE_FILAMENT and ok(e)), key=lambda e: -e["saving"]):
        need = core["with"].get(DEPTH)
        depth_saving, depth_effect = alone(need)
        if depth_saving is None or core["saving"] <= depth_saving:
            continue   # its depth wasn't measured alone, or the core adds nothing to it
        rival = best.get(DEPTH)
        if rival is not None and rival["value"] != need and core["saving"] <= rival["saving"]:
            continue   # another depth alone saves at least as much
        best[BASE_FILAMENT] = core
        if depth_effect is not None:
            best[DEPTH] = depth_effect
        else:
            best.pop(DEPTH, None)   # the file's own depth stays
        break
    inter = max((e for e in effects if e["key"] == INTER and ok(e)), key=lambda e: e["saving"], default=None)
    if inter is not None:
        need = inter["with"].get(DEPTH)
        depth_saving, _ = alone(need)
        chosen = best[DEPTH]["value"] if DEPTH in best else now
        if (need is not None and chosen == need and depth_saving is not None and inter["saving"] > depth_saving
                and not (proven_only and BASE_FILAMENT in best)):
            best[INTER] = inter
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

def _plan_ok(i) -> bool:
    """A stored plan with the fields every reader of it uses (a hand-edited file may hold anything)."""
    return (isinstance(i, dict) and isinstance(i.get("id"), str) and isinstance(i.get("plate"), int)
            and i.get("stage") in ("baseline", "measure", "combine", "done") and isinstance(i.get("candidates"), list)
            and isinstance(i.get("combine"), dict) and isinstance(i.get("source_sha"), str)
            and all(isinstance(c, dict) and {"key", "value", "changes", "with"} <= set(c) for c in i["candidates"]))


class ColorPlans:
    """colorplans.json in the project's folder: measuring plans for multi-color plates."""

    def __init__(self, app):
        self.app = app
        self.path = app.runs.dir / "colorplans.json"
        self.lock = threading.RLock()
        # one stage change at a time: the hub's tick, a new plan's own first tick, Stop, Continue
        # and Delete each wait for the other, so none acts on a stage the other is leaving
        self.ticking = threading.RLock()
        plans = stores.read_json(self.path, {}, "color measuring plans").get("plans", [])
        self.items: dict[str, dict] = {i["id"]: i for i in plans if _plan_ok(i)} if isinstance(plans, list) else {}
        for i in self.items.values():
            i.setdefault("include", []), i.setdefault("skipped", []), i.setdefault("stopped", False), i.setdefault("created", 0.0)

    def save(self) -> None:
        with self.lock:
            stores.write_json(self.path, {"plans": list(self.items.values())})

    def current(self, plate: int) -> dict | None:
        sha = self.app.runs.source_sha
        with self.lock:
            mine = [i for i in self.items.values() if i["source_sha"] == sha and i["plate"] == plate]
        return max(mine, key=lambda i: i["created"]) if mine else None

    def loaded(self, item: dict) -> bool:
        """Whether a plan is of the version of the file that's loaded: only those are shown or run."""
        return item["source_sha"] == self.app.runs.source_sha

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

    def not_ready(self, plate: int) -> tuple[str, str] | None:
        """Why the plate can't be planned yet: (what to tell the person, kind). The kind says what
        waiting will do: "wait" (it will come), "stop" (it won't: the slice failed or was stopped,
        the paint can't be read, the plate is empty) or "setup" (the slicer isn't installed).
        None when everything a plan starts from is there."""
        app = self.app
        why = designer.not_sliced(app, plate)
        if why is not None:
            return why
        st = app.paint.get(plate)
        if st["status"] == "error":
            return st["error"], "stop"
        if st["status"] != "done":
            return "Reading the model's paint.", "wait"
        return None

    def preview(self, plate: int, include: set[str]) -> dict:
        why = self.not_ready(plate)
        if why is not None:
            return {"ready": False, "message": why[0], "waiting": why[1] == "wait"}
        ctx = self.context(plate)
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
        if include is not None and not (isinstance(include, list) and all(isinstance(k, str) for k in include)):
            raise ProjectError("the adjustments to include must be a list of their names")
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

    def needs(self, skip: str | None = None) -> set[str]:
        """The runs that measuring plans still wait for: those of plans that are running
        (of the loaded file, not stopped, not failed, not done), except the plan `skip`."""
        with self.lock:
            live = [i for i in self.items.values() if i["id"] != skip and self.loaded(i)
                    and not i["stopped"] and not i.get("error") and i["stage"] != "done"]
            return {r for i in live for r in self._run_ids(i)}

    def _cancel_queued(self, item: dict, why: str) -> None:
        """Take the plan's waiting slices off the queue, except those something else waits for."""
        keep = designer.needed_elsewhere(self.app, plan=item["id"])
        for run_id in self._run_ids(item):
            if run_id not in keep:
                designer.cancel_queued(self.app, run_id, why)

    def stop(self, pid: str) -> dict:
        with self.ticking:
            item = self.items[pid]
            with self.lock:
                item["stopped"] = True
                self._cancel_queued(item, "stopped")
                self.save()
        return self.view(item)

    def resume(self, pid: str) -> dict:
        with self.ticking:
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
        with self.ticking:
            with self.lock:
                item = self.items.pop(pid, None)
                self.save()
            if item:
                self._cancel_queued(item, "plan deleted")

    def _run_ids(self, item: dict) -> list[str]:
        return [c["run_id"] for c in item["candidates"] if c.get("run_id")] + \
               [v for v in item["combine"].values() if v]

    def _sig(self, item: dict) -> str:
        """What a choice is made from: the test records, the current settings' run and each
        candidate's run with its numbers. A plan that is done chooses again when this changes
        (a test recorded or removed, a failed slice tried again, runs measured again)."""
        app = self.app

        def state(run_id):
            run = app.runs.runs.get(run_id or "")
            if run is None:
                return None
            m = run.get("metrics") or {}
            return [run["id"], run["status"], app.usable(run), m.get("total_s"), m.get("grams")]

        base = app.baseline(item["plate"])
        made_from = [self.records(), state((base or {}).get("id")), [state(c.get("run_id")) for c in item["candidates"]]]
        return hashlib.sha1(json.dumps(made_from, sort_keys=True).encode()).hexdigest()

    def _settled(self, item: dict) -> bool:
        """Nothing the choice reads is on its way: the current settings are measured, and none of
        the plan's own runs is waiting, slicing, or measured by another slicer version (hidden
        until measured again)."""
        app = self.app
        if not app.usable(app.baseline(item["plate"])):
            return False
        for run_id in self._run_ids(item):
            run = app.runs.runs.get(run_id)
            if run and (run["status"] in PENDING or (run["status"] == "done" and not app.runs.measured_now(run))):
                return False
        return True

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

    def _fail(self, item: dict, message: str) -> None:
        with self.lock:
            item["error"] = message
            self.save()

    def tick(self) -> None:
        with self.ticking:
            for item in list(self.items.values()):
                if not self.loaded(item) or item["stopped"] or item.get("error"):
                    continue
                try:
                    if item["stage"] == "done" and item.get("choice_sig") == self._sig(item):
                        continue
                    self._advance(item)
                except ProjectError as e:
                    self._fail(item, str(e))
                except Exception as e:  # noqa: BLE001 - one plan's trouble must not stop the others, or repeat every 2 s
                    traceback.print_exc()
                    self._fail(item, f"measuring stopped on something unexpected ({type(e).__name__}: {e}); "
                                     "delete this plan and start it again")

    def _choices(self, item: dict, data: dict) -> dict:
        now = data["ctx"]["current"]
        return {name: self._combination(item, choose(data["effects"], proven_only=(name == "proven"), current=now))
                for name in ("proven", "any")}

    def _advance(self, item: dict) -> None:
        app = self.app
        plate = item["plate"]
        if item["stage"] != "done":
            # the slicer changed midway: one version for every number, so the plan's own runs
            # that another version measured are sliced again (a done plan leaves that to "Re-measure")
            for run_id in self._run_ids(item):
                run = app.runs.runs.get(run_id)
                if run and run["status"] == "done" and not app.runs.measured_now(run):
                    app.enqueue(run_id, 1)
        if item["stage"] == "baseline":
            why = self.not_ready(plate)
            if why is not None:
                if why[1] == "stop":   # nothing to wait for: say so instead of waiting forever
                    self._fail(item, why[0])
                return
            ctx = self.context(plate)
            cands, skipped = candidates(ctx, set(item["include"]))
            for c in cands:
                c["run_id"] = self._queue(item, c["changes"])
            with self.lock:
                item.update(stage="measure", candidates=cands, skipped=skipped)
                if item["stopped"]:   # Stop arrived while these were being queued
                    self._cancel_queued(item, "stopped")
                self.save()
            return
        if item["stage"] == "measure":
            runs = [app.runs.runs.get(c["run_id"]) for c in item["candidates"]]
            if any(r is not None and r["status"] in PENDING for r in runs):
                return
            why = self.not_ready(plate)   # the current settings sliced again, the paint read again after a restart
            if why is not None:
                if why[1] == "stop":
                    self._fail(item, why[0])
                return
            sig = self._sig(item)
            combine = self._choices(item, self.data(item))
            with self.lock:
                item.update(stage="combine", combine=combine, choice_sig=sig)
                self.save()
            return
        if item["stage"] == "done":
            # what the choice was made from changed: a test recorded or removed, a run tried or measured again
            if not self._settled(item) or self.not_ready(plate) is not None:
                return   # numbers or paint on their way: choosing now would read them as "nothing measured"
            sig = self._sig(item)
            combine = self._choices(item, self.data(item))
            with self.lock:
                item["choice_sig"] = sig
                if combine != item["combine"]:
                    item["combine"] = combine
                    item["stage"] = "combine"
                self.save()
            return
        if item["stage"] == "combine":
            runs = [app.runs.runs.get(r) for r in item["combine"].values() if r]
            if any(r is not None and r["status"] in PENDING for r in runs):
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
        waiting = self.not_ready(item["plate"]) if item["stage"] == "baseline" and not item.get("error") else None
        return {
            "id": item["id"], "plate": item["plate"], "stage": item["stage"], "stopped": item["stopped"],
            "error": item.get("error"), "include": item["include"],
            # what a plan that hasn't started measuring is waiting for, in words
            "waiting": waiting[0] if waiting else None,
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

    def plan_of(pid):
        """A plan of the loaded file, by id: an earlier version's runs would be compared with
        this version's current settings."""
        item = app.colorplans.items.get(pid)
        if item is None:
            raise KeyError("no such measuring plan")
        if not app.colorplans.loaded(item):
            raise ProjectError("this measuring plan belongs to an earlier version of the file")
        return item

    def post_colors(h, route, qs):
        if len(route) == 1:
            body = h._body()
            return h._json(app.colorplans.create(_whole(body.get("plate") or 1, "the plate"), body.get("include")))
        pid, act = route[1], (route[2] if len(route) > 2 else "")
        plan_of(pid)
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
        plate = _whole(body.get("plate") or 1, "the plate")
        ctx = app.colorplans.context(plate) or context(app.project, plate, None, None)
        ids = ctx["filament_ids"]
        kind = body.get("kind")
        if kind not in calibration.KINDS:
            raise ValueError(f"unknown kind of test: {kind}")
        surface = _whole(body.get("surface") or 0, "the filament")
        if surface not in ids:
            raise ValueError("pick the filament the test was about")
        base = _whole(body["base"], "the core filament") if body.get("base") else None
        if base is not None and base not in ids:
            raise ValueError("pick the core filament")
        if kind == "color_depth" and (base is None or base == surface):
            raise ValueError("a color depth test is about a color over another filament: pick the core")
        value = _num(body.get("value"))
        if value is None or value < 0:
            raise ValueError("the value must be a number")
        if kind == "prime_volume":
            # the slicer primes at least the filament's minimal purge: a smaller value was never what printed
            floor = testplate.purge_floor({"filament_minimal_purge_on_wipe_tower":
                                           app.project.used("filament_minimal_purge_on_wipe_tower")}, [surface])
            if floor is not None and value < floor:
                raise ValueError(f"{value:g} mm³ is below this filament's minimal purge on the tower ({floor:g} mm³): the slicer "
                                 f"primed {floor:g} mm³ in that print, so record the result for {floor:g} mm³")
        names = app.project.print_settings.get("filament_settings_id") or []
        colours = app.project.print_settings.get("filament_colour") or []
        labels = {"surface": {"name": names[surface - 1] if surface - 1 < len(names) else None,
                              "colour": colours[surface - 1] if surface - 1 < len(colours) else None}}
        if base and kind == "color_depth":
            labels["base"] = {"name": names[base - 1] if base - 1 < len(names) else None,
                              "colour": colours[base - 1] if base - 1 < len(colours) else None}
        rec = app.hub.calibrations.add(kind, ctx["printer"], ids[surface], value, body.get("verdict"),
                                       ids[base] if base and kind == "color_depth" else None,
                                       str(body.get("note") or "")[:300], labels)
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
        plate = _whole(body.get("plate") or 1, "the plate")
        surfaces, depths = body.get("surfaces") or [], body.get("depths") or list(testplate.DEPTHS)
        if not isinstance(surfaces, list) or not isinstance(depths, list):
            raise ProjectError("the colors and the depths to test must be lists")
        made = testplate.for_project(
            app.project, plate, _whole(body["core"], "the core filament") if body.get("core") else None,
            surfaces, depths, str(body["prime_volume"]) if body.get("prime_volume") else None, app.paint.result(plate))
        name = f"{Path(app.project_info()['name']).stem} - color test.3mf"
        # the plate never replaces the project it's made from, whatever a dialog or the request allowed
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
            path = testplate.save(made, chosen, overwrite=True, source=app.path)  # the dialog asked about replacing
        else:
            path = testplate.save(made, body.get("path") or (Path(app.project_info()["save_dir"]) / name),
                                  bool(body.get("overwrite")), source=app.path)
        return h._json({"saved": str(path), "plate": made.describe()})

    app.extensions.update({"GET paint": get_paint, "GET colors": get_colors, "POST colors": post_colors,
                           "DELETE colors": delete_colors, "GET calibration": get_calibration,
                           "POST calibration": post_calibration, "DELETE calibration": delete_calibration,
                           "POST testplate": post_testplate})


def _test_plate_defaults(ctx: dict) -> dict:
    """What the test plate form starts with: the plate's core and the colors painted over it. When the
    objects have different cores, the core that most painted colors sit on (a painted head over beige
    rather than a body made of colored parts), with its own colors."""
    core, surfaces = ctx["base"], ctx["surfaces"]
    pairs_ = pairs(ctx)
    if core is None and pairs_:
        count: dict[int, int] = {}
        for _, b in pairs_:
            count[b] = count.get(b, 0) + 1
        core = max(count, key=lambda b: (count[b], -b))
        surfaces = sorted({s for s, b in pairs_ if b == core})
    return {"core": core, "surfaces": surfaces[:testplate.MAX_SURFACES], "depths": list(testplate.DEPTHS),
            "zone_mm": testplate.ZONE, "column_mm": [2 * testplate.A, 2 * testplate.B]}


def calibration_view(app, plate: int) -> dict:
    """The test prints recorded for this project's printer, and which concern this plate's filaments."""
    ctx = app.colorplans.context(plate) or context(app.project, plate, None, None)
    ids = ctx["filament_ids"]
    by_id = {v: k for k, v in ids.items()}
    records = app.hub.calibrations.for_printer(ctx["printer"])
    for r in records:
        r["surface_slot"] = by_id.get(r["surface"])
        r["base_slot"] = by_id.get(r.get("base")) if r.get("base") else None
    # the smallest depth shown to look right for each color over the core it sits on
    pair_floors = [{"surface": s, "base": b,
                    "floor": calibration.floor(records, "color_depth", ctx["printer"], ids.get(s), ids.get(b))}
                   for s, b in pairs(ctx)]
    floors: dict[str, float | None] = {}
    if ctx["base"] is not None:   # one core under the plate's objects: a floor per color, as the page lists them
        for p in pair_floors:
            k = str(p["surface"])
            known = floors.get(k, 0.0)
            floors[k] = None if p["floor"] is None or known is None else max(known, p["floor"])
    prime = {str(s): calibration.floor(records, "prime_volume", ctx["printer"], ids.get(s)) for s in used(ctx)}
    return {"printer": ctx["printer"], "records": records, "depth_floors": floors, "pair_floors": pair_floors,
            "prime_floors": prime, "base": ctx["base"], "surfaces": ctx["surfaces"],
            "test_plate": _test_plate_defaults(ctx)}
