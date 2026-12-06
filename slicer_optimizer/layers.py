"""Per-layer data for the browser: summaries plus compact binary toolpaths.

Built once per slice from its G-code (gcode.analyze) and stored next to the
slice in the cache as analysis-v{VERSION}.json and layers-v{VERSION}.bin. The
.bin is written first and the JSON last, each through a temporary file of its
own that replaces it in one step, and the JSON records the .bin's size: a JSON
that doesn't parse or a .bin of another size is rebuilt from the G-code, never
served. A build removes the files earlier versions left in the folder.

Binary layout: for each layer, extrusion segments then travel moves, float32
in the machine's byte order (little-endian wherever the app runs; the page reads
them with typed arrays, which use the same order). An extrusion segment is
EXT_FIELDS (11 floats; readers take the count from analysis["ext_fields"]); a
travel move is TRAVEL_FIELDS (5 floats).
analysis["layers"][i] gives offsets and counts. Consecutive collinear segments
with the same feature, tool and height, and width and speed within
MERGE_WIDTH_MM / MERGE_SPEED_REL, are merged: time and volume add up, width and
speed become length-weighted averages. Bambu splits overhang walls into many
tiny segments with slightly different speeds; merging them keeps the panel's
~500k raw segments browser-sized without changing totals.

Multi-filament plates also get where each filament's plastic goes: into the
part, the prime tower, supports, other lines (priming, skirt, brim) and the
purge between colors, per layer and in total, in the order the tools print on
each layer ("visits"), and the tool changes.

Each layer also has the part's own plastic and footprint (part_mm3, part_bbox),
without supports, tower, skirt, brim and priming lines: what the strength proxy
(metrics.stiffness_proxy) measures.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import math
from array import array
from pathlib import Path

from . import fmt, gcode, quality, stores

VERSION = 15
MERGE_WIDTH_MM = 0.02
OUTLINE_CLOSE_MM = 1.0
MERGE_SPEED_REL = 0.05
EXT_FIELDS = ["x0", "y0", "x1", "y1", "width", "height", "speed", "flow", "time", "feature", "tool"]
TOWER = ("Prime tower",)
SUPPORT = ("Support", "Support interface", "Support transition", "Support ironing")
# Lines that are neither the part, its supports nor the tower: the start G-code's priming lines and
# other machine moves, the skirt, the brim (peeled off the part), and a purge laid down as a line.
OTHER = ("Custom", "Undefined", "Skirt", "Brim", "Flush")
KINDS = ("part", "tower", "support", "other")
ASSUMED_DENSITY = 1.24  # g/cm³ (PLA): used, and flagged, for a filament the G-code gives no density for
QUALITY_FOR = ("bambu",)  # whose plates get the quality proxy: only Bambu Studio projects have tabs that read it
STALE_TEMP_S = 3600       # a temporary file this old belongs to a build that died
TRAVEL_FIELDS = ["x0", "y0", "x1", "y1", "time"]


def _list(cfg: dict, key: str) -> list[str]:
    raw = cfg.get(key, "")
    sep = ";" if ";" in raw else ","
    return [x.strip().strip('"') for x in raw.split(sep) if x.strip()]


def filament_info(a: gcode.Analysis) -> dict:
    """The filaments the plate uses (Bambu's header "filament: 1,6,7" lists their slots; Snapmaker
    Orca's lists the filament used per slot, 0 for the slots it doesn't use).

    Plate-level values (flow cap, cost, density) are given only when every filament
    on the plate shares them; "filaments" has each one's own values.
    """
    cfg = a.config
    try:
        if "filament" not in a.header and a.header.get("filament_mm_each"):
            slots = [i for i, mm in enumerate(a.header["filament_mm_each"]) if mm > 0] or [0]
        else:
            slots = [int(x) - 1 for x in str(a.header.get("filament", "1")).split(",") if x.strip()] or [0]
    except (ValueError, TypeError):
        slots = [0]

    def pick(key, slot, cast=float):
        vals = _list(cfg, key)
        if not vals:
            return None
        try:
            return cast(vals[slot if slot < len(vals) else 0])
        except ValueError:
            return None

    fils = [{"slot": s + 1, "name": pick("filament_settings_id", s, str),
             "max_flow": pick("filament_max_volumetric_speed", s), "density": pick("filament_density", s),
             "cost_per_kg": pick("filament_cost", s), "type": pick("filament_type", s, str),
             # into the page's styles and canvases: only what is a hex color
             "colour": fmt.safe_color(pick("filament_colour", s, str))} for s in slots]

    def shared(key):
        vals = {f[key] for f in fils}
        return vals.pop() if len(vals) == 1 else None

    names = list(dict.fromkeys(f["name"] for f in fils if f["name"]))
    types = list(dict.fromkeys(f["type"] for f in fils if f["type"]))
    return {"slot": fils[0]["slot"], "name": " + ".join(names) or None, "type": " + ".join(types) or None,
            "max_flow": shared("max_flow"), "density": shared("density"), "cost_per_kg": shared("cost_per_kg"),
            "caps_differ": len({f["max_flow"] for f in fils}) > 1, "filaments": fils}


def _percentile_of_arrays(values, weight, q: float, bins: int = 4096) -> float:
    """_weighted_percentile of (values[i], weight(i)) without sorting them all: a histogram finds
    the bin the percentile falls in, and only that bin is sorted. Same result, far less memory
    (3.3 million segments on a painted figurine)."""
    n = len(values)
    if not n:
        return 0.0
    lo, hi = min(values), max(values)
    if hi <= lo:
        return lo
    scale = bins / (hi - lo)
    hist = [0.0] * (bins + 1)
    total = 0.0
    for i in range(n):
        w = weight(i)
        hist[int((values[i] - lo) * scale)] += w
        total += w
    target, acc, b = q * total, 0.0, 0
    for b in range(bins + 1):
        if acc + hist[b] >= target:
            break
        acc += hist[b]
    inside = sorted((values[i], weight(i)) for i in range(n) if int((values[i] - lo) * scale) == b)
    for v, w in inside:
        acc += w
        if acc >= target:
            return v
    return inside[-1][0] if inside else hi


def _weighted_percentile(values: list[tuple[float, float]], q: float) -> float:
    if not values:
        return 0.0
    values.sort()
    total = sum(w for _, w in values)
    acc = 0.0
    for v, w in values:
        acc += w
        if acc >= q * total:
            return v
    return values[-1][0]


def outline_areas(a: gcode.Analysis) -> list[float | None]:
    """Each layer's area inside its outer walls (mm², holes taken out).

    An outer wall loop is a chain of Outer wall segments, with any Overhang wall
    stretch of the same loop, each starting where the last ended; it closes within
    OUTLINE_CLOSE_MM (the seam gap: 0.06 mm on the v7 parts). A loop inside an odd
    number of larger ones is a hole. The loops are the walls' centre lines, so each
    adds half its line width along its length: the part's edge is that far outside
    an outer loop and that far inside a hole's. Bambu sizes lines so that a solid
    layer extrudes this area x its height. None when a layer's loops don't close.
    Arc moves (G2/G3, with arc fitting on) are here as their chords (gcode.ARC_CHORD_MM).
    """
    walls = {i for i, n in enumerate(a.features) if n in ("Outer wall", "Overhang wall")}
    outer = {i for i, n in enumerate(a.features) if n == "Outer wall"}
    chains: list[list[list]] = [[] for _ in a.layers]  # per layer: [points, has Outer wall, layer, edge mm²]
    cur = None
    for i in range(len(a.x0)):
        if a.feat[i] not in walls:
            cur = None
            continue
        start = (a.x0[i], a.y0[i])
        if cur is None or cur[2] != a.layer[i] or cur[0][-1] != start:
            cur = [[start], False, a.layer[i], 0.0]
            chains[a.layer[i]].append(cur)
        end = (a.x1[i], a.y1[i])
        cur[0].append(end)
        cur[1] = cur[1] or a.feat[i] in outer
        cur[3] += math.dist(start, end) * a.width[i] / 2
    out: list[float | None] = []
    for layer_chains in chains:
        loops = [(pts, edge) for pts, has_outer, _, edge in layer_chains if has_outer]  # overhang walls alone are inner walls
        if any(math.dist(p[0], p[-1]) > OUTLINE_CLOSE_MM for p, _ in loops):
            out.append(None)
            continue
        out.append(_enclosed([p for p, _ in loops]) + sum(edge for _, edge in loops))
    return out


def _enclosed(loops: list[list[tuple[float, float]]]) -> float:
    """Area inside these closed polylines, even-odd: a loop inside an odd number of others is a hole."""
    shapes = []
    for p in loops:
        twice = sum(p[k - 1][0] * p[k][1] - p[k][0] * p[k - 1][1] for k in range(len(p)))  # shoelace, closed
        xs, ys = [q[0] for q in p], [q[1] for q in p]
        shapes.append((abs(twice) / 2, (min(xs), min(ys), max(xs), max(ys)), p))
    if not shapes:
        return 0.0
    shapes.sort(key=lambda s: -s[0])
    # A loop's depth is how many larger loops hold its first point. A grid over the layer finds the
    # loops whose box holds that point; asking every larger loop took seconds per layer on a panel
    # of thousands of holes (3 s at 16,000). Loops go into the grid largest first, each after its own
    # depth is known, so a cell lists exactly the larger loops whose box touches it.
    n = max(1, int(math.sqrt(len(shapes))))
    gx0, gy0 = min(b[0] for _, b, _ in shapes), min(b[1] for _, b, _ in shapes)
    gx1, gy1 = max(b[2] for _, b, _ in shapes), max(b[3] for _, b, _ in shapes)
    kx = n / (gx1 - gx0) if gx1 > gx0 else 0.0
    ky = n / (gy1 - gy0) if gy1 > gy0 else 0.0
    cells: dict[tuple[int, int], list[int]] = {}
    total = 0.0
    for k, (area, (x0, y0, x1, y1), p) in enumerate(shapes):
        x, y = p[0]
        depth = 0
        for j in cells.get((min(n - 1, int((x - gx0) * kx)), min(n - 1, int((y - gy0) * ky))), ()):
            _, (bx0, by0, bx1, by1), q = shapes[j]
            if bx0 <= x <= bx1 and by0 <= y <= by1 and _inside(x, y, q):
                depth += 1
        total += -area if depth % 2 else area
        for cx in range(min(n - 1, int((x0 - gx0) * kx)), min(n - 1, int((x1 - gx0) * kx)) + 1):
            for cy in range(min(n - 1, int((y0 - gy0) * ky)), min(n - 1, int((y1 - gy0) * ky)) + 1):
                cells.setdefault((cx, cy), []).append(k)
    return total


def _inside(x: float, y: float, poly: list[tuple[float, float]]) -> bool:
    """Ray casting: is (x, y) inside the closed polygon?"""
    c = False
    for k in range(len(poly)):
        (x0, y0), (x1, y1) = poly[k - 1], poly[k]
        if (y0 > y) != (y1 > y) and x < (x1 - x0) * (y - y0) / (y1 - y0) + x0:
            c = not c
    return c


def build(a: gcode.Analysis, with_quality: bool = True) -> tuple[dict, bytes]:
    """The analysis (what goes into the JSON) and the toolpath blob of a read G-code.

    with_quality=False leaves the quality proxy out ("quality": None): it is a third
    of the work on a large plate, and only some projects have a view that reads it.
    """
    fil = filament_info(a)
    cap = fil["max_flow"]
    n_layers = len(a.layers)
    ext_by_layer: list[list[int]] = [[] for _ in range(n_layers)]
    for i, layer in enumerate(a.layer):
        ext_by_layer[layer].append(i)
    tr_by_layer: list[list[int]] = [[] for _ in range(n_layers)]
    for i, layer in enumerate(a.tlayer):
        tr_by_layer[layer].append(i)
    seams_by_layer: list[list[list[float]]] = [[] for _ in range(n_layers)]
    for i, layer in enumerate(a.seam_layer):
        seams_by_layer[layer].append([round(a.seam_x[i], 2), round(a.seam_y[i], 2)])

    heights = a.layer_heights()
    outlines = outline_areas(a)
    out = array("f")
    layers = []
    feature_totals: dict[int, list[float]] = {}  # feature -> [time, volume, length]
    kind_of = [("tower" if n in TOWER else "support" if n in SUPPORT else "other" if n in OTHER else "part")
               for n in a.features]
    tool_totals: dict[int, dict[str, float]] = {}  # tool -> {kind: mm³}
    roles_by_layer: dict[int, dict[str, float]] = {}
    for (l, r), t in a.layer_role_time.items():
        if t > 0:
            roles_by_layer.setdefault(l, {})[a.roles[r]] = round(t, 3)
    raw_segments = merged_segments = 0
    for li in range(n_layers):
        ext_off = len(out)
        flows: list[tuple[float, float]] = []
        near_cap_s = 0.0
        volume = length = 0.0
        merged = 0
        bx0 = by0 = math.inf
        bx1 = by1 = -math.inf
        part_volume = 0.0  # the part's own plastic and footprint: no supports, tower, skirt, brim or priming
        px0 = py0 = math.inf
        px1 = py1 = -math.inf
        visits: list[dict] = []  # the tools in the order they print on this layer, with what each puts where
        cur = None  # [x0,y0,x1,y1,w,h,speed,flow,time,feat, vol, tool]
        for i in ext_by_layer[li]:
            x0, y0, x1, y1 = a.x0[i], a.y0[i], a.x1[i], a.y1[i]
            w, h, v, q, t, f, vol = a.width[i], a.height[i], a.speed[i], a.flow[i], a.time[i], a.feat[i], a.volume[i]
            tool = a.tool[i]
            kind = kind_of[f]
            if not visits or visits[-1]["tool"] != tool:
                visits.append({"tool": tool, "part": 0.0, "tower": 0.0, "support": 0.0, "other": 0.0})
            visits[-1][kind] += vol
            tt = tool_totals.setdefault(tool, {"part": 0.0, "tower": 0.0, "support": 0.0, "other": 0.0})
            tt[kind] += vol
            seg_len = math.hypot(x1 - x0, y1 - y0)
            raw_segments += 1
            bx0 = min(bx0, x0, x1); by0 = min(by0, y0, y1)
            bx1 = max(bx1, x0, x1); by1 = max(by1, y0, y1)
            if kind == "part":
                part_volume += vol
                px0 = min(px0, x0, x1); py0 = min(py0, y0, y1)
                px1 = max(px1, x0, x1); py1 = max(py1, y0, y1)
            volume += vol
            length += seg_len
            flows.append((q, seg_len))
            if cap and q >= 0.95 * cap:
                near_cap_s += t
            ft = feature_totals.setdefault(f, [0.0, 0.0, 0.0])
            ft[0] += t
            ft[1] += vol
            ft[2] += seg_len
            if (cur is not None and cur[9] == f and cur[11] == tool and abs(cur[4] - w) < MERGE_WIDTH_MM and abs(cur[5] - h) < 1e-3
                    and abs(cur[6] - v) <= MERGE_SPEED_REL * max(cur[6], v) and cur[2] == x0 and cur[3] == y0):
                dx1, dy1 = cur[2] - cur[0], cur[3] - cur[1]
                dx2, dy2 = x1 - x0, y1 - y0
                if abs(dx1 * dy2 - dy1 * dx2) <= 1e-4 * (abs(dx1) + abs(dy1)) * (abs(dx2) + abs(dy2)) \
                        and dx1 * dx2 + dy1 * dy2 >= 0:
                    l1 = math.hypot(dx1, dy1)
                    tot = l1 + seg_len
                    if tot > 0:
                        cur[4] = (cur[4] * l1 + w * seg_len) / tot
                        cur[6] = (cur[6] * l1 + v * seg_len) / tot
                    cur[2], cur[3] = x1, y1
                    cur[8] += t
                    cur[10] += vol
                    continue
            if cur is not None:
                out.extend(_finish(cur))
                merged += 1
            cur = [x0, y0, x1, y1, w, h, v, q, t, f, vol, tool]
        if cur is not None:
            out.extend(_finish(cur))
            merged += 1
        merged_segments += merged
        tr_off = len(out)
        for i in tr_by_layer[li]:
            out.extend((a.tx0[i], a.ty0[i], a.tx1[i], a.ty1[i], a.ttime[i]))
        info = a.layers[li]
        layers.append({
            "index": li, "z": info["z"], "h": heights[li],
            "time_s": round(a.layer_time.get(li, 0.0), 3), "time_by_role": roles_by_layer.get(li, {}),
            "volume_mm3": round(volume, 2), "length_mm": round(length, 1),
            "part_mm3": round(part_volume, 2),
            "part_bbox": [round(px0, 2), round(py0, 2), round(px1, 2), round(py1, 2)] if px0 <= px1 else None,
            "max_flow": round(max((q for q, _ in flows), default=0.0), 3),
            "p95_flow": round(_weighted_percentile(flows, 0.95), 3),
            "near_cap_s": round(near_cap_s, 2),
            "bbox": [round(bx0, 2), round(by0, 2), round(bx1, 2), round(by1, 2)] if merged else None,
            "outline_mm2": None if outlines[li] is None else round(outlines[li], 2),
            "seams": seams_by_layer[li],
            "ext_offset": ext_off, "ext_count": merged,
            "travel_offset": tr_off, "travel_count": len(tr_by_layer[li]),
            "visits": [{"tool": vi["tool"], **{k: round(vi[k], 2) for k in KINDS}} for vi in visits],
        })

    if len(a.x0):
        bbox = [min(min(a.x0), min(a.x1)), min(min(a.y0), min(a.y1)), max(max(a.x0), max(a.x1)), max(max(a.y0), max(a.y1))]
    else:
        bbox = [0, 0, 1, 1]
    seg_len_of = lambda i: math.hypot(a.x1[i] - a.x0[i], a.y1[i] - a.y0[i])  # noqa: E731
    analysis = {
        "version": VERSION,
        "ext_fields": EXT_FIELDS, "travel_fields": TRAVEL_FIELDS,
        "features": a.features,
        "filament": fil,
        "bbox": [round(v, 3) for v in bbox],
        "total_s": round(a.total_s, 3),
        "model_s": round(a.model_s, 3),
        "bambu_total_s": round(a.bambu_total_s, 3),
        "bambu_model_s": round(a.bambu_model_s, 3),
        "prepare_s": round(a.prepare_s, 3),
        "time_by_feature": {k: round(v, 3) for k, v in a.time_by_feature().items()},
        "bambu_time_by_feature": {k: round(v, 3) for k, v in a.time_by_feature(bambu=True).items()},
        "feature_totals": {a.features[f]: {"time_s": round(t, 3), "volume_mm3": round(vol, 2), "length_mm": round(ln, 1)}
                           for f, (t, vol, ln) in feature_totals.items()},
        "extruded_mm": round(a.extruded_mm, 3),
        "unreadable_lines": a.unreadable,
        # manual filament changes (M600 / PAUSE): the layer, its height, the tool printing then
        "pauses": [{"layer": p["layer"], "z": round(p["z"], 3), "tool": p["tool"]} for p in a.pauses],  # G-code lines skipped because a number in them couldn't be read
        "flow": {"cap": cap, "p95": round(_percentile_of_arrays(a.flow, seg_len_of, 0.95), 3),
                 "max": round(max(a.flow, default=0.0), 3),
                 "near_cap_s": round(sum(l["near_cap_s"] for l in layers), 2)},
        "filaments": _filament_use(a, fil, tool_totals, layers),
        "segments": {"raw": raw_segments, "merged": merged_segments, "travel": len(a.tx0)},
        "quality": quality.measure(a) if with_quality else None,
        "layers": layers,
        "bin_bytes": len(out) * out.itemsize,  # the toolpath blob's size, checked when the two files are read back
    }
    return analysis, out.tobytes()


def _finish(cur: list) -> tuple:
    x0, y0, x1, y1, w, h, v, q, t, f, vol, tool = cur
    seg_len = math.hypot(x1 - x0, y1 - y0)
    flow = vol * v / seg_len if seg_len > 0 else q
    return (x0, y0, x1, y1, w, h, v, flow, t, float(f), float(tool))


def _filament_use(a: gcode.Analysis, fil: dict, tool_totals: dict[int, dict[str, float]], layers: list[dict]) -> dict:
    """Where each filament's plastic goes: grams into the part, the prime tower, supports and other
    lines (the start G-code's priming, skirt, brim), counted from the toolpaths, and the purge between
    colors ("flush": fed with the nozzle parked, so no toolpath), the layers it prints on, its visits
    (one per layer it prints on, more if it comes back), and the visits that put less into the part
    than into the tower. "grams" is all of it. "slicer_g" is the slicer's own total for the slot, to
    check the count against. A filament the G-code names no density for is weighed at ASSUMED_DENSITY
    and says so ("density_assumed"). When the print pauses for a manual filament change,
    "after_pause_g" is the part of it printed after the first pause: on a toolchanger a head can get
    another spool there, so the plastic before and after can be two different filaments."""
    density = {f["slot"]: f["density"] for f in fil.get("filaments", [])}
    pause_at = a.pauses[0]["segment"] if a.pauses else None
    after: dict[int, float] = {}
    if pause_at is not None:
        for i in range(pause_at, len(a.volume)):
            after[a.tool[i]] = after.get(a.tool[i], 0.0) + a.volume[i]
    colour = {f["slot"]: f.get("colour") for f in fil.get("filaments", [])}
    name = {f["slot"]: f.get("name") for f in fil.get("filaments", [])}
    each_g = a.header.get("filament_g_each") or []
    slots_listed = [f["slot"] for f in fil.get("filaments", [])]
    out = []
    for tool in sorted(set(tool_totals) | set(a.flush_mm3)):
        if tool == gcode.NO_TOOL:
            continue
        kinds = tool_totals.get(tool) or dict.fromkeys(KINDS, 0.0)
        flush = a.flush_mm3.get(tool, 0.0)
        slot = tool + 1
        d = density.get(slot) or ASSUMED_DENSITY
        on_layers = [l["index"] for l in layers if l["index"] > 0 and any(v["tool"] == tool for v in l["visits"])]
        visits = [v for l in layers if l["index"] > 0 for v in l["visits"] if v["tool"] == tool]
        if "filament" in a.header:   # Bambu: one value per filament the header lists
            k = slots_listed.index(slot) if slot in slots_listed else -1
            slicer_g = each_g[k] if 0 <= k < len(each_g) else None
        else:                        # Snapmaker Orca: one value per slot
            slicer_g = each_g[tool] if tool < len(each_g) else None
        out.append({
            "slot": slot, "name": name.get(slot), "colour": colour.get(slot), "density": density.get(slot),
            "density_assumed": not density.get(slot),
            **{f"{k}_g": round(kinds[k] * d / 1000, 3) for k in KINDS},
            "flush_g": round(flush * d / 1000, 3),
            "grams": round((sum(kinds.values()) + flush) * d / 1000, 3),
            "slicer_g": slicer_g,
            "layers": len(on_layers), "first_layer": on_layers[0] if on_layers else None,
            "last_layer": on_layers[-1] if on_layers else None,
            "visits": len(visits),
            "visits_more_tower_than_part": sum(1 for v in visits if v["part"] < v["tower"]),
            "after_pause_g": round(after.get(tool, 0.0) * d / 1000, 3) if pause_at is not None else None,
        })
    return {"tool_changes": a.tool_changes, "by_filament": out,
            "tower_g": round(sum(f["tower_g"] for f in out), 3), "support_g": round(sum(f["support_g"] for f in out), 3),
            "part_g": round(sum(f["part_g"] for f in out), 3), "other_g": round(sum(f["other_g"] for f in out), 3),
            "flush_g": round(sum(f["flush_g"] for f in out), 3)}


def paths(folder: Path, plate: int) -> tuple[Path, Path, Path]:
    return (folder / f"plate_{plate}.gcode.gz", folder / f"analysis-v{VERSION}.json", folder / f"layers-v{VERSION}.bin")


# What a build leaves or left in a slice's folder: the two files of any version (the .tmp is how
# versions up to 13 wrote the .bin), and the temporary files of a build in progress.
_VERSIONED = re.compile(r"(?:analysis-v(\d+)\.json|layers-v(\d+)\.(?:bin|tmp))")
_TEMP = re.compile(r"\.(?:analysis|layers)-v\d+\.(?:json|bin)\..*\.tmp")


def _stored(ajson: Path, abin: Path) -> dict | None:
    """The analysis kept in the folder, or None when there is none to use: a file is missing, the
    JSON doesn't parse (a write cut short), it is another version's, or the .bin isn't the size the
    JSON says. None means "read the G-code again", so a damaged pair heals itself."""
    try:
        analysis = json.loads(ajson.read_text())
        size = abin.stat().st_size
    except (OSError, ValueError):
        return None
    if not isinstance(analysis, dict) or analysis.get("version") != VERSION or analysis.get("bin_bytes") != size:
        return None
    return analysis


def _replace_with(path: Path, data: bytes) -> None:
    """Write path in one step, through a temporary file of this write's own: a reader never sees
    half a file, and two builds of the same slice (the app and the command line) don't share one."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _drop_superseded(folder: Path) -> None:
    """Remove what earlier versions of this module left in the folder, and temporary files of builds
    that died. Nothing reads another version's analysis, and an owl's is 156 MB. A newer version's
    files stay: they belong to a newer app using the same cache."""
    now = time.time()
    try:
        entries = list(folder.iterdir())
    except OSError:
        return
    for f in entries:
        try:
            m = _VERSIONED.fullmatch(f.name)
            if m and int(m.group(1) or m.group(2)) < VERSION:
                f.unlink()
            elif _TEMP.fullmatch(f.name) and now - f.stat().st_mtime > STALE_TEMP_S:
                f.unlink()
        except OSError:
            pass  # gone already, or not ours to remove: the next build tries again


def load_or_build(folder: Path, plate: int) -> dict:
    gz, ajson, abin = paths(folder, plate)
    analysis = _stored(ajson, abin)
    if analysis is not None:
        return analysis
    if not gz.exists():
        raise FileNotFoundError(f"no G-code for plate {plate} in {folder}")
    t0 = time.monotonic()
    a = gcode.analyze(gz)
    analysis, blob = build(a, with_quality=a.producer in QUALITY_FOR)
    # what reading this G-code took, kept so estimates stay right when it's read from here next time
    analysis["build_s"] = round(time.monotonic() - t0, 2)
    _replace_with(abin, blob)
    try:
        # last, and whole: its presence says the pair is complete. NaN or infinity would be written
        # as text a browser can't parse, so an analysis holding one is refused here, with its name.
        stores.write_json(ajson, analysis, indent=None, allow_nan=False)
    except ValueError as e:
        raise ValueError(f"the analysis of plate {plate} holds a number that isn't finite ({e})") from e
    _drop_superseded(folder)
    return analysis


class NoSuchLayer(IndexError, ValueError):
    """A layer index outside the analysis. Both an IndexError (it is one) and a ValueError (what the
    app's routes answer as a bad request)."""


def layer_blob(folder: Path, plate: int, analysis: dict, index: int) -> bytes:
    """One layer's segments: uint32 ext_count, uint32 travel_count, then the floats.

    Only for a layer the analysis has: a negative index would count from the end
    and hand back another layer than the one asked for."""
    _, _, abin = paths(folder, plate)
    count = len(analysis["layers"])
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < count:
        raise NoSuchLayer(f"no layer {index!r}: this plate has layers 0 to {count - 1}")
    layer = analysis["layers"][index]
    n_ext, n_tr = layer["ext_count"], layer["travel_count"]
    start = layer["ext_offset"] * 4
    size = (n_ext * len(EXT_FIELDS) + n_tr * len(TRAVEL_FIELDS)) * 4
    with open(abin, "rb") as f:
        f.seek(start)
        body = f.read(size)
    return array("I", [n_ext, n_tr]).tobytes() + body


def bundle_blob(folder: Path, plate: int, analysis: dict) -> bytes:
    """Every layer's extrusion segments for the 3D view.

    uint32 layer count, then per layer: float32 z, float32 h, uint32 count,
    and that many extrusion segments (EXT_FIELDS floats each). Travel is left out.
    """
    _, _, abin = paths(folder, plate)
    parts = [array("I", [len(analysis["layers"])]).tobytes()]
    with open(abin, "rb") as f:
        for layer in analysis["layers"]:
            n = layer["ext_count"]
            parts.append(array("f", [layer["z"], layer["h"]]).tobytes() + array("I", [n]).tobytes())
            f.seek(layer["ext_offset"] * 4)
            parts.append(f.read(n * len(EXT_FIELDS) * 4))
    return b"".join(parts)
