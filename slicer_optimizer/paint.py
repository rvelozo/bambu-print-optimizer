"""What a multi-color painted model is made of, read from the 3MF without slicing it.

A painted triangle carries a paint_color string: hexadecimal digits that,
read from the last one back, are the 4-bit nibbles the slicer's TriangleSelector
wrote (Snapmaker/OrcaSlicer v2.4.2 src/libslic3r/TriangleSelector.cpp,
serialize / deserialize; Model.cpp get_triangle_as_string). Each node starts
with a nibble: its low two bits are how many of its sides are split (0 for a
leaf). A leaf's state is the nibble's high two bits, or, when both are set,
the next nibbles (15 for each 1111 read, plus the last one, plus 3). A split
node's high two bits are its special side, and its 2, 3 or 4 children follow,
the last child first. Children are the triangles between the sides' midpoints
(TriangleSelector::perform_split), so each leaf's area and height come from
the triangle itself. State k paints filament k; state 0 leaves the part's own
filament. Whole-triangle paint is the common case: "4", "8", "0C", "1C" are
filaments 1 to 4.

For each filament this gives the painted area, split by faces within 45° of
vertical (sides) and faces pointing up or down, and the layers it appears on
(sliced at each layer's middle, as the slicer does). Layers with several colors
predict tool changes: an estimate, since the slicer drops paint thinner than a
line and orders tools to save changes. Paint this code can't read (a string
that doesn't decode, however long or deeply nested, or a filament number above
255) is counted as unreadable, never guessed, and never stops the rest from
being read.

What is on a plate: the build items of the plate's instances (the k-th item of
an object is its instance k, which is how Bambu Studio's reader, bbs_3mf.cpp
_create_object_instance, rebuilds them), and of each object the parts that
print (normal_part: modifiers, negative parts and support volumes have meshes
too, but they are not shapes of plastic). A model file can hold several
objects' meshes: parts of one object share a file, and files written by other
tools keep every mesh in 3D/3dmodel.model. A mirrored instance turns its
triangles inside out, so its faces are read the other way round. Each object
also gets its own row (by_object): the colors painted on it and the filament
under them, which is what a test print has to have shown.

Streaming keeps memory low: a 2.5-million-triangle owl (257 MB of XML) reads in
about ten seconds with about 100 MB, wherever the mesh is kept. Results are
cached per file.
"""

from __future__ import annotations

import json
import math
import re
import xml.etree.ElementTree as ET
import zipfile
from array import array
from pathlib import Path

VERSION = 3
SIDE_LIMIT = math.sin(math.radians(45))   # |normal z| below this: a side face
MAX_STATE = 255        # filament numbers are kept one byte each; slicers stop far below
MAX_LAYERS = 200_000   # a 1 m print at 0.005 mm: beyond this the layer height isn't a printer's
MODEL = "3D/3dmodel.model"
# an object's start, a vertex or a triangle, in the order the file has them
_TOKEN = re.compile(rb'<object\b[^>]*?\bid="(\d+)"|<vertex x="([^"]+)" y="([^"]+)" z="([^"]+)"'
                    rb'|<triangle v1="(\d+)" v2="(\d+)" v3="(\d+)"([^>]*)/>')
_PAINT = re.compile(rb'paint_color="([0-9A-Fa-f]+)"')
CHUNK = 8 << 20


class PaintError(ValueError):
    pass


# ---- the paint string ----------------------------------------------------------------------

def _mid(p, q):
    return ((p[0] + q[0]) * 0.5, (p[1] + q[1]) * 0.5, (p[2] + q[2]) * 0.5)


def split(verts: tuple, sides: int, special: int) -> list[tuple]:
    """The children of a split triangle, in the slicer's order (perform_split)."""
    a, b, c = verts[special % 3], verts[(special + 1) % 3], verts[(special + 2) % 3]
    if sides == 1:
        m = _mid(c, b)
        return [(a, b, m), (m, c, a)]
    if sides == 2:
        m1, m2 = _mid(b, a), _mid(a, c)
        return [(a, m1, m2), (m1, b, m2), (b, c, m2)]
    if sides == 3:
        a, b, c = verts            # special side is always 0
        mab, mbc, mca = _mid(b, a), _mid(c, b), _mid(a, c)
        return [(a, mab, mca), (mab, b, mbc), (mbc, c, mca), (mab, mbc, mca)]
    raise PaintError(f"a triangle can't have {sides} split sides")


def leaves(code: str, verts: tuple) -> list[tuple[int, tuple]]:
    """(state, triangle) for every painted piece of one source triangle.

    Read with a list of triangles still to come instead of a function calling itself: a
    string nested a thousand splits deep (no slicer writes one, a hostile file can) must
    fail as a bad string, not as Python running out of stack."""
    pos = len(code) - 1

    def nibble() -> int:
        nonlocal pos
        if pos < 0:
            raise PaintError("paint string ends early")
        v = int(code[pos], 16)
        pos -= 1
        return v

    out: list[tuple[int, tuple]] = []
    todo = [verts]   # triangles whose node comes next in the string, the next one last
    while todo:
        tri = todo.pop()
        n = nibble()
        sides = n & 0b11
        if sides == 0:
            if (n & 0b1100) == 0b1100:
                more, nxt = 0, nibble()
                while nxt == 0b1111:
                    more += 1
                    nxt = nibble()
                out.append((nxt + 15 * more + 3, tri))
            else:
                out.append((n >> 2, tri))
            continue
        todo.extend(split(tri, sides, n >> 2))   # the last child is written first
    if pos != -1:
        raise PaintError("paint string has digits left over")
    return out


def whole_state(code: bytes) -> int | None:
    """The state of a triangle painted as one piece, without decoding it ("4" -> 1, "1C" -> 4)."""
    if len(code) == 1:
        d = int(code, 16)
        return d >> 2 if d & 0b11 == 0 and d & 0b1100 != 0b1100 else None
    if len(code) == 2 and code[1:] in (b"C", b"c") and code[:1] not in (b"F", b"f"):
        return int(code[:1], 16) + 3
    return None


def whole_code(state: int) -> str:
    """The paint string of a triangle painted as one piece with this state (1 -> "4", 4 -> "1C")."""
    if state < 0:
        raise PaintError(f"no paint state {state}")
    if state < 3:
        nibbles = [state << 2]
    else:
        n, nibbles = state - 3, [0b1100]
        while n >= 15:
            nibbles.append(15)
            n -= 15
        nibbles.append(n)
    return "".join("0123456789ABCDEF"[d] for d in reversed(nibbles))


# ---- the model's structure -----------------------------------------------------------------

def _matrix(text: str | None) -> tuple:
    """A 3MF transform (12 numbers, row vectors times the matrix), or the identity."""
    if not text:
        return (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)
    v = [float(x) for x in text.split()]
    return tuple(v) if len(v) == 12 else (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)


def _compose(m: tuple, n: tuple) -> tuple:
    """m then n (row vectors: p' = p M N)."""
    a = [[m[0], m[1], m[2]], [m[3], m[4], m[5]], [m[6], m[7], m[8]], [m[9], m[10], m[11]]]
    b = [[n[0], n[1], n[2]], [n[3], n[4], n[5]], [n[6], n[7], n[8]]]
    out = []
    for r in range(4):
        for c in range(3):
            out.append(sum(a[r][k] * b[k][c] for k in range(3)) + (n[9 + c] if r == 3 else 0.0))
    return tuple(out)


def _apply(m: tuple, x: float, y: float, z: float) -> tuple[float, float, float]:
    return (x * m[0] + y * m[3] + z * m[6] + m[9], x * m[1] + y * m[4] + z * m[7] + m[10],
            x * m[2] + y * m[5] + z * m[8] + m[11])


NS = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02",
      "p": "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"}


def _left_handed(m: tuple) -> bool:
    """Whether a transform mirrors: its triangles come out wound the other way."""
    det = (m[0] * (m[4] * m[8] - m[5] * m[7]) - m[1] * (m[3] * m[8] - m[5] * m[6])
           + m[2] * (m[3] * m[7] - m[4] * m[6]))
    return det < 0


def _slot(value, what: str) -> int:
    """A filament number from the file, within what's kept per painted piece."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise PaintError(f"{what} names filament {value!r}") from None
    if not 1 <= n <= MAX_STATE:
        raise PaintError(f"{what} names filament {n}")
    return n


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _events(f):
    """The XML's start and end events; a file that isn't XML is a paint error like any other."""
    try:
        yield from ET.iterparse(f, events=("start", "end"))
    except ET.ParseError as e:
        raise PaintError(f"the model's structure can't be read ({e})") from None


def _structure(z: zipfile.ZipFile) -> tuple[dict[str, list | None], list[tuple[str, tuple]]]:
    """The model's objects and build items: ({object id: its components [(path, object id, matrix)],
    or None for an object that is a mesh itself}, [(object id, matrix)] in the file's order).

    Read as a stream that lets go of every vertex and triangle as it passes: a project whose
    mesh sits inside 3D/3dmodel.model (files not written by a slicer's window do that) would
    otherwise be held whole as a tree, 12 times the size of its XML (324 MB for a 28 MB model).
    """
    objects: dict[str, list | None] = {}
    items: list[tuple[str, tuple]] = []
    path_attr = f"{{{NS['p']}}}path"
    with z.open(MODEL) as f:
        stack: list = []
        current = None
        for event, el in _events(f):
            tag = _local(el.tag)
            if event == "start":
                stack.append(el)
                if tag == "object" and el.get("id") is not None:
                    current = el.get("id")
                    objects.setdefault(current, None)
                continue
            stack.pop()
            if tag in ("vertex", "triangle"):
                if stack:
                    stack[-1].remove(el)
            elif tag == "component" and current is not None and el.get("objectid") is not None:
                comps = objects[current] if objects[current] is not None else []
                comps.append(((el.get(path_attr) or "/" + MODEL).lstrip("/"), el.get("objectid"), _matrix(el.get("transform"))))
                objects[current] = comps
            elif tag == "object":
                current = None
            elif tag == "item" and el.get("objectid") is not None:
                items.append((el.get("objectid"), _matrix(el.get("transform"))))
    return objects, items


def _meshes_on_plate(z: zipfile.ZipFile, plate: int) -> list[dict]:
    """The printed mesh volumes on a plate: {"path", "object" (the mesh's id in that file),
    "matrix", "extruder" (the filament under the paint), "item" (the plate object it belongs to)}."""
    objects, items = _structure(z)
    try:
        settings = ET.fromstring(z.read("Metadata/model_settings.config"))
    except ET.ParseError as e:
        raise PaintError(f"the objects' settings can't be read ({e})") from None
    obj_extruder: dict[str, int] = {}
    parts: dict[tuple, tuple[str, int | None]] = {}   # (object, part) -> (subtype, the part's own filament)
    for o in settings.findall("object"):
        md = {m.get("key"): m.get("value") for m in o.findall("metadata") if m.get("key")}
        obj_extruder[o.get("id")] = _slot(md.get("extruder") or 1, f"object {o.get('id')}")
        for part in o.findall("part"):
            pmd = {m.get("key"): m.get("value") for m in part.findall("metadata") if m.get("key")}
            own = _slot(pmd["extruder"], f"a part of object {o.get('id')}") if pmd.get("extruder") else None
            parts[(o.get("id"), part.get("id"))] = (part.get("subtype") or "normal_part", own)
    on_plate = None
    for pl in settings.findall("plate"):
        md = {m.get("key"): m.get("value") for m in pl.findall("metadata") if m.get("key")}
        if int(md.get("plater_id") or 0) == plate:
            on_plate = set()
            for mi in pl.findall("model_instance"):
                mmd = {m.get("key"): m.get("value") for m in mi.findall("metadata") if m.get("key")}
                if mmd.get("object_id") is not None:
                    on_plate.add((mmd["object_id"], int(mmd.get("instance_id") or 0)))
    out = []
    seen: dict[str, int] = {}
    for oid, item_m in items:
        instance = seen.get(oid, 0)   # an object's items are its instances, in order
        seen[oid] = instance + 1
        if on_plate is not None and (oid, instance) not in on_plate:
            continue
        comps = objects.get(oid)
        if comps is None:
            out.append({"path": MODEL, "object": oid, "matrix": item_m, "extruder": obj_extruder.get(oid, 1), "item": oid})
            continue
        for path, sub, comp_m in comps:
            subtype, own = parts.get((oid, sub), ("normal_part", None))
            if subtype != "normal_part":
                continue   # a modifier, a negative part, a support volume: a mesh, but not a printed shape
            out.append({"path": path, "object": sub, "matrix": _compose(comp_m, item_m),
                        "extruder": own or obj_extruder.get(oid, 1), "item": oid})
    return out


# ---- reading the mesh ----------------------------------------------------------------------

def _stream(z: zipfile.ZipFile, path: str):
    """The member's bytes in chunks that end on a line break."""
    with z.open(path) as f:
        rest = b""
        while True:
            block = f.read(CHUNK)
            if not block:
                if rest:
                    yield rest
                return
            block = rest + block
            cut = block.rfind(b"\n")
            if cut < 0:
                rest = block
                continue
            yield block[:cut + 1]
            rest = block[cut + 1:]


def examine(source: str | Path | bytes, plate: int = 1, layer_height: float = 0.2,
            first_layer: float | None = None) -> dict:
    """Paint area per filament (sides, tops, bottoms), the layers each appears on, and what that
    predicts, for the printed volumes on one plate; and per object, the colors painted on it."""
    import io
    first = first_layer or layer_height
    if not (math.isfinite(layer_height) and layer_height > 0 and math.isfinite(first) and first > 0):
        raise PaintError(f"the project's layer height ({layer_height!r}) isn't a height a printer uses")
    z = zipfile.ZipFile(io.BytesIO(source) if isinstance(source, bytes) else source)
    volumes = _meshes_on_plate(z, plate)
    area: dict[int, list[float]] = {}            # filament -> [side, top, bottom] mm²
    whole: dict[int, int] = {}                   # filament -> triangles painted with it as one piece
    unreadable = unpainted = 0.0
    tri_count = painted = split_tris = 0
    # every painted piece's filament and height range, kept compact (millions of triangles)
    p_fil, p_lo, p_hi = array("B"), array("f"), array("f")
    # per plate object and the filament under its paint: the colors painted there, and what's left bare
    on_object: dict[tuple[str, int], dict] = {}
    by_path: dict[str, dict[str, list[dict]]] = {}
    for vol in volumes:
        by_path.setdefault(vol["path"], {}).setdefault(vol["object"], []).append(vol)
        on_object.setdefault((vol["item"], vol["extruder"]), {"painted": set(), "unpainted": 0.0})
    for path, wanted in by_path.items():
        active: list[tuple] = []   # the volumes made of the mesh being read, each with its own placed vertices
        for chunk in _stream(z, path):
            for tm in _TOKEN.finditer(chunk):
                if tm.group(1) is not None:      # a new object: its mesh's vertices count from zero again
                    active = [(vol, _left_handed(vol["matrix"]), on_object[(vol["item"], vol["extruder"])],
                               array("d"), array("d"), array("d")) for vol in wanted.get(tm.group(1).decode(), ())]
                    continue
                if not active:
                    continue
                if tm.group(2) is not None:
                    x, y, zz = float(tm.group(2)), float(tm.group(3)), float(tm.group(4))
                    for vol, _, _, xs, ys, zs in active:
                        px, py, pz = _apply(vol["matrix"], x, y, zz)
                        xs.append(px); ys.append(py); zs.append(pz)
                    continue
                i, j, k = int(tm.group(5)), int(tm.group(6)), int(tm.group(7))
                pm = _PAINT.search(tm.group(8))
                st = 0 if pm is None else whole_state(pm.group(1))
                for vol, mirrored, mine, xs, ys, zs in active:
                    base = vol["extruder"]
                    tri_count += 1
                    try:
                        a, b, c = (xs[i], ys[i], zs[i]), (xs[j], ys[j], zs[j]), (xs[k], ys[k], zs[k])
                    except IndexError:
                        raise PaintError(f"{path} has a triangle with a corner its mesh doesn't have") from None
                    ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
                    vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
                    nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
                    norm = math.sqrt(nx * nx + ny * ny + nz * nz)
                    if norm == 0:
                        continue
                    facing = -nz / norm if mirrored else nz / norm
                    cls = 0 if abs(facing) <= SIDE_LIMIT else (1 if facing > 0 else 2)
                    if pm is not None:
                        painted += 1
                    if st is not None:
                        fil = st if st > 0 else base
                        slot = area.get(fil)
                        if slot is None:
                            slot = area[fil] = [0.0, 0.0, 0.0]
                        slot[cls] += norm / 2
                        whole[fil] = whole.get(fil, 0) + 1
                        if st == 0:
                            unpainted += norm / 2
                            mine["unpainted"] += norm / 2
                        else:
                            mine["painted"].add(st)
                        p_fil.append(fil); p_lo.append(min(a[2], b[2], c[2])); p_hi.append(max(a[2], b[2], c[2]))
                        continue
                    split_tris += 1
                    try:
                        pieces = leaves(pm.group(1).decode().upper(), (a, b, c))
                        if any(s > MAX_STATE for s, _ in pieces):
                            raise PaintError("a filament number above 255")
                    except (PaintError, ValueError, IndexError):
                        unreadable += norm / 2
                        continue
                    for s, t in pieces:
                        fil = s if s > 0 else base
                        piece = _area(t)
                        area.setdefault(fil, [0.0, 0.0, 0.0])[cls] += piece
                        if s == 0:
                            unpainted += piece
                            mine["unpainted"] += piece
                        else:
                            mine["painted"].add(s)
                        p_fil.append(fil); p_lo.append(min(t[0][2], t[1][2], t[2][2])); p_hi.append(max(t[0][2], t[1][2], t[2][2]))
    z.close()
    if not tri_count:
        raise PaintError(f"no triangles on plate {plate}")
    if not len(p_fil):
        raise PaintError(f"none of plate {plate}'s triangles could be read")
    zmin, zmax = min(p_lo), max(p_hi)
    height = zmax - zmin
    n_layers = 1 + max(0, math.ceil(round((height - first) / layer_height, 6)))
    if n_layers > MAX_LAYERS:
        raise PaintError(f"{height:.0f} mm in layers of {layer_height:g} mm would be {n_layers:,} layers: "
                         "the project's layer height isn't a height a printer uses")
    mid0, mid1 = first / 2, first + layer_height / 2
    on = {f: bytearray(n_layers) for f in area}
    ones = b"\x01" * n_layers
    for q in range(len(p_fil)):
        lo, hi = p_lo[q] - zmin, p_hi[q] - zmin
        if hi < mid0:
            continue
        a_i = 0 if lo <= mid0 else max(1, math.ceil((lo - first) / layer_height + 0.5))
        b_i = 0 if hi < mid1 else min(n_layers - 1, math.floor((hi - first) / layer_height + 0.5))
        if a_i <= b_i:
            on[p_fil[q]][a_i:b_i + 1] = ones[:b_i - a_i + 1]
    per_layer = [sum(on[f][i] for f in on) for i in range(n_layers)]
    total = sum(sum(v) for v in area.values()) or 1.0
    side_total = sum(v[0] for v in area.values()) or 1.0
    rows = []
    for fil in sorted(area):
        side, top, bottom = area[fil]
        rows.append({"slot": fil, "area_mm2": round(side + top + bottom, 1), "side_mm2": round(side, 1),
                     "top_mm2": round(top, 1), "bottom_mm2": round(bottom, 1),
                     "share": round((side + top + bottom) / total, 4), "side_share": round(side / side_total, 4),
                     "layers": sum(on[fil]), "whole_triangles": whole.get(fil, 0)})
    by_side = sorted(rows, key=lambda r: -r["side_mm2"])
    return {
        "version": VERSION, "plate": plate, "triangles": tri_count, "painted_triangles": painted,
        "split_triangles": split_tris, "unreadable_mm2": round(unreadable, 1), "unpainted_mm2": round(unpainted, 1),
        "area_mm2": round(total, 1), "height_mm": round(height, 3), "layers": n_layers,
        "layer_height": layer_height, "first_layer": first,
        "base_filaments": sorted({v["extruder"] for v in volumes}),
        "by_filament": rows,
        # each plate object with the filament under its paint (a part with a filament of its own is a
        # row of its own): the colors painted over it are what a color-depth test has to have shown
        "by_object": [{"object": item, "base": base, "painted": sorted(o["painted"]), "unpainted_mm2": round(o["unpainted"], 1)}
                      for (item, base), o in sorted(on_object.items())],
        "colors_per_layer": {str(k): per_layer.count(k) for k in sorted(set(per_layer))},
        "predicted_tool_changes": sum(max(0, k - 1) for k in per_layer),
        "base_candidates": [r["slot"] for r in by_side[:2]],
    }


def _area(t: tuple) -> float:
    (ax, ay, az), (bx, by, bz), (cx, cy, cz) = t
    ux, uy, uz = bx - ax, by - ay, bz - az
    vx, vy, vz = cx - ax, cy - ay, cz - az
    nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
    return math.sqrt(nx * nx + ny * ny + nz * nz) / 2


# ---- cached per file -----------------------------------------------------------------------

def cached(folder: Path, key: str, plate: int, compute, extra: str = "") -> dict:
    """Read a result stored under key (the file's hash), or compute and store it. `extra` names
    what else the result depends on (the layer heights it was read with)."""
    from . import stores
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"paint-v{VERSION}-{key[:24]}-p{plate}{'-' + extra if extra else ''}.json"
    if path.exists():
        try:
            out = json.loads(path.read_text())
            if isinstance(out, dict) and out.get("version") == VERSION:
                return out
        except (OSError, ValueError):
            pass   # a damaged copy: read the model again
    out = compute()
    stores.write_json(path, out, indent=None)
    return out
