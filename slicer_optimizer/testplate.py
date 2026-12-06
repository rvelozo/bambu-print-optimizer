"""A test print for the Colors tab, made from the project's own printer, process and filaments.

Most painted figures are mostly walls, so the test is walls too: upright elliptical
columns, one per color depth, each wearing vertical bands of a surface color over the
core filament (the object's own filament, the one the inside is made of). The bands are
8, 2 and 1 mm wide, so a wide patch and thin ones show how far the core shows through at
that depth. Each surface color gets its own height zone, so every layer prints the core
and one color: no layer pays for more tool changes than a figure would.

Thin lines at one end of each column count the millimeters of its depth (none for the
column with no limit), so the columns can still be told apart once printed. A column's
depth is its object's own "Maximum width of a segmented region" setting; the plate's
prime volume can be set too, to test both on one print. That one is a print-wide change
and is made the way every variant's is (Project.build), which also lists it among the
project's changed settings: Snapmaker Orca prints the preset's value for any setting
that list doesn't name (a plate "made with prime volume 20" without the entry sliced to
22.50 g with an 8.80 g tower, the same as at the project's 45; with it, 18.65 g and 4.95 g).

The file is built the way the slicers write a project (the same layout as the column
plate made by hand on 03/12, which Snapmaker Orca sliced to 22.50 g, 1h20m55s and 80
tool changes), with the project's project_settings.config. Same inputs give the same
bytes, so slicing it again reuses the cache.
"""

from __future__ import annotations

import io
import json
import math
import os
import uuid
import zipfile
from pathlib import Path

from . import paths
from .paint import whole_code
from .project3mf import Change, Project, ProjectError

A, B = 16.0, 8.0          # the column's half length and half width (mm)
ZONE = 8.0                # height of each surface color's zone (mm)
PITCH = 2 * B + 10.0      # columns' spacing (mm)
DEPTHS = (0, 1, 2, 3)     # the depths a column can have: whole millimeters, as the lines count them
MAX_SURFACES = 4
# bands along the column, from the marked end: (width mm, kind). C = a surface color band,
# T1..T3 = the thin lines that count millimeters, K = core.
BANDS = [(2.5, "K"), (1.2, "T1"), (1.2, "K"), (1.2, "T2"), (1.2, "K"), (1.2, "T3"), (2.0, "K"),
         (8.0, "C"), (2.0, "K"), (2.0, "C"), (2.0, "K"), (1.0, "C")]
BANDS.append((2 * A - sum(w for w, _ in BANDS), "K"))
_NS = uuid.UUID("6b1f3c2e-0d7a-4f43-9b0e-3c5d2f8a9e71")


class TestPlate:
    """The plate as made: the file's bytes and what's on it, for the page to describe."""

    def __init__(self, data: bytes, columns: list[dict], height_mm: float, zones: list[int], core: int,
                 prime_volume: str | None, notes: list[str] | None = None):
        self.data, self.columns, self.height_mm = data, columns, height_mm
        self.zones, self.core, self.prime_volume = zones, core, prime_volume
        self.notes = notes or []   # what the person should check in the slicer (a change it may not keep)

    def describe(self) -> dict:
        return {"columns": self.columns, "height_mm": self.height_mm, "zones": self.zones, "core": self.core,
                "prime_volume": self.prime_volume, "size_mm": [2 * A, 2 * B], "notes": self.notes}


def _uuid(*parts) -> str:
    return str(uuid.uuid5(_NS, "/".join(str(p) for p in parts)))


def _stations(edges: list[float]) -> list[float]:
    """Where the column's outline bends: the band edges, closer near the ends, every 0.6 mm between."""
    xs = set(edges)
    for d in (0.03, 0.1, 0.25, 0.5, 0.9, 1.4, 2.0):
        xs.add(round(-A + d, 6))
        xs.add(round(A - d, 6))
    x = -A + 2.6
    while x < A - 2.3:
        xs.add(round(x, 6))
        x += 0.6
    return [x for x in sorted(xs) if x in edges or all(abs(x - e) >= 0.12 for e in edges)]


def column_mesh(ticks: int, zones: list[int], core: int) -> tuple[list[tuple], list[tuple], float]:
    """Vertices, triangles (v1, v2, v3, state) and volume of one column, centered on its box."""
    edges = [-A]
    for w, _ in BANDS:
        edges.append(round(edges[-1] + w, 6))
    edges[-1] = A
    xs = _stations(edges)
    height = ZONE * len(zones)
    V: list[tuple] = []
    idx: dict[tuple, int] = {}

    def vid(p):
        key = (round(p[0], 6), round(p[1], 6), round(p[2], 6))
        if key not in idx:
            idx[key] = len(V)
            V.append(key)
        return idx[key]

    def half(i):
        t = xs[i] / A
        return 0.0 if abs(t) >= 1.0 else B * math.sqrt(1.0 - t * t)

    def up(i, z):
        return vid((xs[i], half(i), z))

    def lo(i, z):
        return vid((xs[i], -half(i), z))

    def cen(i, z):
        return vid((xs[i], 0.0, z))

    T: list[tuple] = []

    def add(p, q, r, state):
        if p != q and q != r and p != r:
            T.append((p, q, r, state))

    def kind_at(xm):
        for k in range(len(BANDS)):
            if edges[k] <= xm <= edges[k + 1]:
                return BANDS[k][1]
        raise ValueError(xm)

    for i in range(len(xs) - 1):
        kind = kind_at(0.5 * (xs[i] + xs[i + 1]))
        for k, zone in enumerate(zones):
            z0, z1 = k * ZONE, (k + 1) * ZONE
            if kind == "C" or (kind.startswith("T") and int(kind[1]) <= ticks):
                state = zone
            else:
                state = core
            # side y > 0, walked from x[i+1] back to x[i] (counter-clockwise seen from above)
            b0, b1, t1, t0 = up(i + 1, z0), up(i, z0), up(i, z1), up(i + 1, z1)
            add(b0, b1, t1, state)
            add(b0, t1, t0, state)
            # side y < 0, walked from x[i] to x[i+1]
            b0, b1, t1, t0 = lo(i, z0), lo(i + 1, z0), lo(i + 1, z1), lo(i, z1)
            add(b0, b1, t1, state)
            add(b0, t1, t0, state)
        H = height
        add(cen(i, H), cen(i + 1, H), up(i + 1, H), core)
        add(cen(i, H), up(i + 1, H), up(i, H), core)
        add(lo(i, H), lo(i + 1, H), cen(i + 1, H), core)
        add(lo(i, H), cen(i + 1, H), cen(i, H), core)
        add(cen(i, 0.0), up(i + 1, 0.0), cen(i + 1, 0.0), core)
        add(cen(i, 0.0), up(i, 0.0), up(i + 1, 0.0), core)
        add(lo(i, 0.0), cen(i + 1, 0.0), lo(i + 1, 0.0), core)
        add(lo(i, 0.0), cen(i, 0.0), cen(i + 1, 0.0), core)
    # closed and consistently oriented: every directed edge once, and its reverse present
    directed: dict[tuple, int] = {}
    for t in T:
        for u, v in ((t[0], t[1]), (t[1], t[2]), (t[2], t[0])):
            directed[(u, v)] = directed.get((u, v), 0) + 1
    if any(n != 1 for n in directed.values()) or any((v, u) not in directed for (u, v) in directed):
        raise ProjectError("the test column's mesh isn't closed")
    vol = 0.0
    for t in T:
        p, q, r = V[t[0]], V[t[1]], V[t[2]]
        vol += (p[0] * (q[1] * r[2] - q[2] * r[1]) - p[1] * (q[0] * r[2] - q[2] * r[0])
                + p[2] * (q[0] * r[1] - q[1] * r[0])) / 6.0
    V = [(p[0], p[1], p[2] - height / 2.0) for p in V]
    return V, T, vol


def _bed(settings: dict) -> tuple[float, float, float, float]:
    """The printable area's box: x0, y0, x1, y1."""
    pts = []
    for p in settings.get("printable_area") or []:
        try:
            x, y = (float(v) for v in str(p).split("x"))
            pts.append((x, y))
        except ValueError:
            continue
    if not pts:
        raise ProjectError("the printer's printable area isn't in the project")
    return min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)


def _first_float(v) -> float | None:
    if isinstance(v, list):
        v = v[0] if v else None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def placement(settings: dict, n: int, at: tuple[float, float] | None = None) -> list[tuple[float, float]]:
    """Each column's center: in a row along y around the bed's middle, clear of the prime tower."""
    x0, y0, x1, y1 = _bed(settings)
    span_y = (n - 1) * PITCH + 2 * B
    if span_y > (y1 - y0) - 10 or 2 * A > (x1 - x0) - 10:
        raise ProjectError("the test plate doesn't fit on this printer's bed")
    if at is None:
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        tx, ty, tw = (_first_float(settings.get(k)) for k in ("wipe_tower_x", "wipe_tower_y", "prime_tower_width"))
        if tx is not None and tw is not None and tx - 5 < cx + A and cx - A < tx + tw + 5:
            # the tower's columns of the bed overlap the plate's: use the wider side of the bed
            left, right = tx - 5 - x0, x1 - (tx + tw + 5)
            cx = (x0 + tx - 5) / 2.0 if left >= right else (tx + tw + 5 + x1) / 2.0
            if (left if left >= right else right) < 2 * A:
                raise ProjectError("the prime tower leaves no room for the test plate; move it in the slicer first")
    else:
        cx, cy = at
    return [(cx, cy + (k - (n - 1) / 2.0) * PITCH) for k in range(n)]


def _depth_name(d: int) -> str:
    return "Color depth: no limit (0)" if d == 0 else f"Color depth: {d} mm"


def _whole(v, what: str) -> int:
    """A whole number from a request (3, "3"), refusing what only looks like one (2.7, True)."""
    if isinstance(v, bool) or not isinstance(v, (int, str)):
        raise ProjectError(f"{what} must be a whole number, not {v!r}")
    try:
        return int(v)
    except ValueError:
        raise ProjectError(f"{what} must be a whole number, not {v!r}") from None


def purge_floor(settings: dict, slots: list[int]) -> float | None:
    """The largest minimal purge on the tower among these filaments: the slicer primes at least
    that much whatever the prime volume says, so a smaller prime volume can't be tested."""
    purge = settings.get("filament_minimal_purge_on_wipe_tower") or []
    floors = [_first_float(purge[s - 1]) for s in slots if 0 < s <= len(purge)] if isinstance(purge, list) else []
    return max((f for f in floors if f is not None and math.isfinite(f)), default=None)


def make(settings_raw: bytes, application: str | None, core: int, surfaces: list[int], depths: list[int],
         prime_volume: str | None = None, at: tuple[float, float] | None = None, presets=None) -> TestPlate:
    """Build the test plate. `settings_raw` is the project's project_settings.config as stored;
    `surfaces` are the colors to test, one height zone each from the bed up; `depths` the
    columns' color depths in whole millimeters. `presets` are the project's system presets
    (found from the settings when not given): a prime volume is recorded against them."""
    settings = json.loads(settings_raw)
    n_fil = len(settings.get("filament_settings_id") or settings.get("filament_colour") or [])
    core = _whole(core, "the core filament")
    if not 1 <= core <= n_fil:
        raise ProjectError(f"filament {core} isn't one of the project's {n_fil}")
    surfaces = [_whole(s, "a color to test") for s in surfaces]
    if not surfaces:
        raise ProjectError("pick at least one color to test over the core")
    if len(surfaces) > MAX_SURFACES:
        raise ProjectError(f"a test plate tests at most {MAX_SURFACES} colors")
    if any(not 1 <= s <= n_fil or s == core for s in surfaces) or len(set(surfaces)) != len(surfaces):
        raise ProjectError("the colors to test must be the project's filaments, each once, other than the core")
    depths = sorted({_whole(d, "a color depth") for d in depths})
    if not depths or any(d not in DEPTHS for d in depths):
        raise ProjectError("color depths for the test are 0 (no limit), 1, 2 or 3 mm")
    if prime_volume is not None:
        pv = _first_float(prime_volume)
        if pv is None or not math.isfinite(pv) or pv <= 0:
            raise ProjectError("the prime volume must be a positive number")
        if "prime_volume" not in settings:
            raise ProjectError("this project has no prime volume setting to change")
        floor = purge_floor(settings, [core, *surfaces])
        if floor is not None and pv < floor:
            raise ProjectError(f"a prime volume of {pv:g} mm³ can't be tested with these filaments: the slicer primes at least "
                               f"their minimal purge on the tower ({floor:g} mm³) instead")
        prime_volume = f"{pv:g}"
    height = ZONE * len(surfaces)
    centers = placement(settings, len(depths), at)
    pieces = []
    for n, (d, (x, y)) in enumerate(zip(depths, centers)):
        V, T, vol = column_mesh(d, surfaces, core)
        pieces.append({"vol_id": 2 * n + 1, "obj_id": 2 * n + 2, "name": _depth_name(d), "depth": d, "V": V, "T": T,
                       "vol": vol, "x": x, "y": y, "file": f"3D/Objects/object_{n + 1}.model"})
    key = (core, tuple(surfaces), tuple(depths), prime_volume)
    data = _package(pieces, settings_raw, application, height, key)
    notes: list[str] = []
    if prime_volume is not None:
        # the finished plate is a project like any other; its prime volume changes the way a
        # variant's does, which keeps the slicer's list of changed settings true
        plate = Project("color test.3mf", presets=presets, data=data)
        data = plate.build([Change("prime_volume", prime_volume)])
        notes = list(plate.notes)
    cols = [{"name": p["name"], "depth_mm": p["depth"], "lines": p["depth"], "volume_cm3": round(p["vol"] / 1000, 2),
             "y": round(p["y"], 2)} for p in pieces]
    return TestPlate(data, cols, height, surfaces, core, prime_volume, notes)


def _model_file(obj_id: int, V: list[tuple], T: list[tuple], key) -> str:
    o = io.StringIO()
    o.write('<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xml:lang="en-US" '
            'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
            'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
            'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n'
            ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n <resources>\n'
            f'  <object id="{obj_id}" p:UUID="{_uuid(key, "mesh", obj_id)}" type="model">\n   <mesh>\n    <vertices>\n')
    for p in V:
        o.write(f'     <vertex x="{p[0]:.6f}" y="{p[1]:.6f}" z="{p[2]:.6f}"/>\n')
    o.write('    </vertices>\n    <triangles>\n')
    codes: dict[int, str] = {}
    for t in T:
        code = codes.setdefault(t[3], whole_code(t[3]))
        o.write(f'     <triangle v1="{t[0]}" v2="{t[1]}" v3="{t[2]}" paint_color="{code}"/>\n')
    o.write('    </triangles>\n   </mesh>\n  </object>\n </resources>\n <build/>\n</model>\n')
    return o.getvalue()


def _package(pieces: list[dict], settings_raw: bytes, application: str | None, height: float, key) -> bytes:
    core = key[0]
    main = ['<?xml version="1.0" encoding="UTF-8"?>',
            '<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
            'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
            'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">']
    if application:
        main.append(f' <metadata name="Application">{application}</metadata>')
    main += [' <metadata name="BambuStudio:3mfVersion">1</metadata>',
             ' <metadata name="Title">Color test plate</metadata>',
             ' <metadata name="Description">Made by Slicer Optimizer: upright columns with bands of each color over '
             'the core filament, one column per color depth (its own Maximum width of a segmented region). The thin '
             'lines at one end count the millimeters.</metadata>',
             ' <resources>']
    for p in pieces:
        main += [f'  <object id="{p["obj_id"]}" p:UUID="{_uuid(key, "object", p["obj_id"])}" type="model">',
                 '   <components>',
                 f'    <component p:path="/{p["file"]}" objectid="{p["vol_id"]}" '
                 f'p:UUID="{_uuid(key, "component", p["obj_id"])}" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>',
                 '   </components>', '  </object>']
    main += [' </resources>', f' <build p:UUID="{_uuid(key, "build")}">']
    tr = "1 0 0 0 1 0 0 0 1"
    for p in pieces:
        main.append(f'  <item objectid="{p["obj_id"]}" p:UUID="{_uuid(key, "item", p["obj_id"])}" '
                    f'transform="{tr} {p["x"]:g} {p["y"]:g} {height / 2.0:g}" printable="1"/>')
    main += [' </build>', '</model>', '']

    ms = ['<?xml version="1.0" encoding="UTF-8"?>', '<config>']
    for p in pieces:
        ms += [f'  <object id="{p["obj_id"]}">', f'    <metadata key="name" value="{p["name"]}"/>',
               f'    <metadata key="extruder" value="{core}"/>',
               f'    <metadata key="mmu_segmented_region_max_width" value="{p["depth"]:g}"/>',
               '    <metadata key="mmu_segmented_region_interlocking_depth" value="0"/>',
               f'    <part id="{p["vol_id"]}" subtype="normal_part">', f'      <metadata key="name" value="{p["name"]}"/>',
               '      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>',
               '      <mesh_stat edges_fixed="0" degenerate_facets="0" facets_removed="0" facets_reversed="0" '
               'backwards_edges="0"/>', '    </part>', '  </object>']
    ms += ['  <plate>', '    <metadata key="plater_id" value="1"/>', '    <metadata key="plater_name" value="Color test"/>',
           '    <metadata key="locked" value="false"/>', '    <metadata key="filament_map_mode" value="Auto For Flush"/>']
    for n, p in enumerate(pieces):
        ms += ['    <model_instance>', f'      <metadata key="object_id" value="{p["obj_id"]}"/>',
               '      <metadata key="instance_id" value="0"/>', f'      <metadata key="identify_id" value="{101 + n}"/>',
               '    </model_instance>']
    ms += ['  </plate>', '  <assemble>']
    for p in pieces:
        ms.append(f'   <assemble_item object_id="{p["obj_id"]}" instance_id="0" '
                  f'transform="{tr} {p["x"]:g} {p["y"]:g} {height / 2.0:g}" offset="0 0 0" />')
    ms += ['  </assemble>', '</config>', '']

    rels = ('<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
            ' <Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n</Relationships>\n')
    mrels = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">']
    for n, p in enumerate(pieces):
        mrels.append(f' <Relationship Target="/{p["file"]}" Id="rel-{n + 1}" '
                     'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>')
    mrels += ['</Relationships>', '']
    ctypes = ('<?xml version="1.0" encoding="UTF-8"?>\n<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
              ' <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
              ' <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
              ' <Default Extension="png" ContentType="image/png"/>\n <Default Extension="gcode" ContentType="text/x.gcode"/>\n</Types>\n')
    sinfo = ('<?xml version="1.0" encoding="UTF-8"?>\n<config>\n  <header>\n    <header_item key="X-BBL-Client-Type" value="slicer"/>\n'
             '    <header_item key="X-BBL-Client-Version" value=""/>\n  </header>\n</config>\n')
    files = [("[Content_Types].xml", ctypes), ("_rels/.rels", rels), ("3D/3dmodel.model", "\n".join(main)),
             ("3D/_rels/3dmodel.model.rels", "\n".join(mrels))]
    files += [(p["file"], _model_file(p["vol_id"], p["V"], p["T"], key)) for p in pieces]
    files += [("Metadata/model_settings.config", "\n".join(ms)), ("Metadata/project_settings.config", settings_raw),
              ("Metadata/slice_info.config", sinfo),
              ("Metadata/filament_sequence.json", '{"plate_1":{"nozzle_sequence":[],"optimal_assignment":[],"sequence":[]}}')]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in files:
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))  # fixed: same inputs, same bytes
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, content if isinstance(content, bytes) else content.encode())
    return buf.getvalue()


def for_project(project, plate: int, core: int | None, surfaces: list[int] | None, depths: list[int],
                prime_volume: str | None = None, paint_result: dict | None = None) -> TestPlate:
    """The test plate for a project's plate: its core filament and painted colors unless given."""
    if core is None:
        bases = sorted({int(o.extruder or 1) for o in project.objects_on_plate(plate)})
        if len(bases) != 1:
            raise ProjectError("the objects on this plate don't share one filament: pick the core")
        core = bases[0]
    if not surfaces:
        surfaces = [f["slot"] for f in (paint_result or {}).get("by_filament", []) if f["slot"] != core]
    return make(project._print_raw, project.application, core, list(surfaces)[:MAX_SURFACES], depths, prime_volume,
                presets=project.presets)


def save(plate: TestPlate, dest: str | Path, overwrite: bool = False, source: str | Path | None = None) -> Path:
    """Write the plate to dest. `source` is the project it was made from: the plate never
    replaces that file, whoever said "replace" (a Save dialog's own question included)."""
    path = Path(dest).expanduser()
    if path.suffix.lower() != ".3mf":
        path = path.with_name(path.name + ".3mf")
    # the same file under any spelling (case, links), and the same place spelled through a folder
    # that doesn't exist yet ("new/../Owl.3mf"), which nothing on disk can compare
    if source is not None and (paths.same_file(path, source) or path.resolve() == Path(source).expanduser().resolve()):
        raise ProjectError(f"{path.name} is the project this test plate is made from: save the plate under another name")
    if path.exists() and not overwrite:
        raise ProjectError(f"{path.name} already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    # a temporary file of its own ("<name>.tmp" could be someone's file, or another save's),
    # created the ordinary way so the plate gets the permissions any saved file would
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(plate.data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path
