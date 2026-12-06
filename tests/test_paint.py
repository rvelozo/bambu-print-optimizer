"""Reading painted triangles (paint_color) without slicing: the decoder against the slicer's
encoding, and area, sides and layers on a small made-up model."""

import io
import math
import tempfile
import unittest
import zipfile
from pathlib import Path

from slicer_optimizer import paint

TRI = ((0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (0.0, 2.0, 0.0))   # area 2


def encode(node) -> str:
    """The slicer's serialize(): node is a state (leaf) or (sides, special, [children])."""
    bits: list[int] = []

    def push(n, k):
        bits.extend((n >> i) & 1 for i in range(k))

    def ser(nd):
        if isinstance(nd, int):
            push(0, 2)
            if nd >= 3:
                push(3, 2)
                n = nd - 3
                while n >= 15:
                    push(15, 4)
                    n -= 15
                push(n, 4)
            else:
                push(nd, 2)
            return
        sides, special, children = nd
        push(sides, 2)
        push(special, 2)
        for child in reversed(children):
            ser(child)

    ser(node)
    digits = [sum(bits[i + k] << k for k in range(4)) for i in range(0, len(bits), 4)]
    return "".join("0123456789ABCDEF"[d] for d in reversed(digits))


def area(t):
    return paint._area(t)


class DecoderTest(unittest.TestCase):
    def test_whole_triangles(self):
        self.assertEqual([encode(s) for s in (1, 2, 3, 4, 20)], ["4", "8", "0C", "1C", "2FC"])   # the owl's codes; 20 = 15 + 2 + 3
        for state in (0, 1, 2, 3, 4, 7, 17, 18, 40):
            code = encode(state)
            self.assertEqual([s for s, _ in paint.leaves(code, TRI)], [state])
        self.assertEqual([paint.whole_state(c) for c in (b"4", b"8", b"0C", b"1C")], [1, 2, 3, 4])

    def test_split_triangles_keep_their_areas(self):
        for sides, special in ((1, 0), (1, 2), (2, 1), (3, 0)):
            states = list(range(1, sides + 2))
            got = paint.leaves(encode((sides, special, states)), TRI)
            self.assertEqual(sorted(s for s, _ in got), states)
            self.assertAlmostEqual(sum(area(t) for _, t in got), 2.0, places=9)
        # two sides split: the corner child and its neighbor are a quarter each, the last half
        got = dict(paint.leaves(encode((2, 0, [1, 2, 3])), TRI))
        self.assertEqual([round(area(got[s]) / 2, 4) for s in (1, 2, 3)], [0.25, 0.25, 0.5])
        # nested: a quarter split again into halves
        got = paint.leaves(encode((3, 0, [1, (1, 0, [2, 3]), 1, 1])), TRI)
        by = {}
        for s, t in got:
            by[s] = by.get(s, 0) + area(t)
        self.assertEqual({s: round(a / 2, 4) for s, a in by.items()}, {1: 0.75, 2: 0.125, 3: 0.125})

    def test_bad_strings_are_refused(self):
        for code in ("1", "41", "C"):   # split with no children, digits left over, state cut short
            with self.assertRaises(paint.PaintError):
                paint.leaves(code, TRI)


def project(triangles: list[tuple[tuple, str | None]], layer_height=0.2) -> bytes:
    """A one-object 3MF in Bambu's layout with these triangles (each three points and a paint code)."""
    verts, tris = [], []
    for pts, code in triangles:
        base = len(verts)
        verts.extend(pts)
        attr = f' paint_color="{code}"' if code else ""
        tris.append(f'<triangle v1="{base}" v2="{base + 1}" v3="{base + 2}"{attr}/>')
    mesh = ('<?xml version="1.0" encoding="UTF-8"?>\n<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
            '<resources><object id="1" type="model"><mesh><vertices>\n' +
            "\n".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts) +
            "\n</vertices><triangles>\n" + "\n".join(tris) + "\n</triangles></mesh></object></resources></model>\n")
    main = ('<?xml version="1.0" encoding="UTF-8"?>\n<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
            'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"><resources>'
            '<object id="2" type="model"><components><component p:path="/3D/Objects/object_1.model" objectid="1" '
            'transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object></resources>'
            '<build><item objectid="2" transform="2 0 0 0 2 0 0 0 2 100 100 5"/></build></model>')
    settings = ('<?xml version="1.0" encoding="UTF-8"?>\n<config><object id="2"><metadata key="name" value="t"/>'
                '<metadata key="extruder" value="3"/><part id="1" subtype="normal_part"><metadata key="name" value="t"/></part>'
                '</object><plate><metadata key="plater_id" value="1"/><model_instance><metadata key="object_id" value="2"/>'
                '</model_instance></plate></config>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("3D/3dmodel.model", main)
        z.writestr("3D/Objects/object_1.model", mesh)
        z.writestr("Metadata/model_settings.config", settings)
    return buf.getvalue()


class ExamineTest(unittest.TestCase):
    def test_area_sides_layers_and_the_base(self):
        # scaled 2x by the build item: a 1 mm wall becomes 2 mm, a 1x1 roof quad 2x2
        wall_low = (((0, 0, 0), (1, 0, 0), (1, 0, 1)), "4")          # filament 1, z 0..2 mm
        wall_high = (((0, 0, 1), (1, 0, 1), (0, 0, 2)), "8")          # filament 2, z 2..4 mm
        roof = (((0, 0, 2), (1, 0, 2), (0, 1, 2)), None)              # unpainted: the part's filament (3)
        r = paint.examine(project([wall_low, wall_high, roof]), 1, layer_height=0.2, first_layer=0.2)
        rows = {f["slot"]: f for f in r["by_filament"]}
        self.assertAlmostEqual(rows[1]["side_mm2"], 2.0, places=6)          # (2 x 2) / 2
        self.assertAlmostEqual(rows[2]["side_mm2"], 2.0, places=6)
        self.assertAlmostEqual(rows[3]["top_mm2"] + rows[3]["bottom_mm2"], 2.0, places=6)
        self.assertEqual(r["layers"], 20)                                   # 4 mm at 0.2
        self.assertEqual((rows[1]["layers"], rows[2]["layers"]), (10, 10))
        self.assertEqual(r["base_filaments"], [3])
        self.assertEqual(r["triangles"], 3)
        self.assertEqual(r["unreadable_mm2"], 0)


def edit(data: bytes, edits: dict) -> bytes:
    """The 3MF with some members' text passed through a function."""
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as zin, zipfile.ZipFile(buf, "w") as zout:
        for info in zin.infolist():
            text = zin.read(info.filename).decode()
            zout.writestr(info, edits[info.filename](text) if info.filename in edits else text)
    return buf.getvalue()


WALL_LOW = (((0, 0, 0), (1, 0, 0), (1, 0, 1)), "4")
WALL_HIGH = (((0, 0, 1), (1, 0, 1), (0, 0, 2)), "8")
ROOF = (((0, 0, 2), (1, 0, 2), (0, 1, 2)), None)      # counter-clockwise seen from above: it faces up


class HostileAndOddFiles(unittest.TestCase):
    def test_a_string_nested_past_pythons_stack_is_one_unreadable_triangle(self):
        deep = "8" * 1100 + "4" + "1" * 1100                       # 1100 one-side splits, as the encoder writes them
        self.assertEqual(len(paint.leaves(deep, TRI)), 1101)
        with self.assertRaises(paint.PaintError):
            paint.leaves("1" * 1200, TRI)                          # splits with no end
        r = paint.examine(project([WALL_LOW, WALL_HIGH, (WALL_LOW[0], "1" * 1200)]), 1)
        self.assertEqual(sorted(f["slot"] for f in r["by_filament"]), [1, 2])   # the rest is read
        self.assertEqual(r["unreadable_mm2"], 2.0)

    def test_a_filament_number_above_255_is_unreadable_not_a_crash(self):
        r = paint.examine(project([WALL_LOW, WALL_HIGH, (WALL_LOW[0], paint.whole_code(300))]), 1)
        self.assertEqual((sorted(f["slot"] for f in r["by_filament"]), r["unreadable_mm2"]), ([1, 2], 2.0))
        self.assertIn(255, [f["slot"] for f in paint.examine(project([WALL_LOW, (WALL_HIGH[0], paint.whole_code(255))]), 1)["by_filament"]])

    def test_layer_heights_no_printer_uses_are_refused(self):
        for lh in (0.0, -0.2, float("nan"), 1e-7):
            with self.assertRaises(paint.PaintError, msg=lh):
                paint.examine(project([WALL_LOW, WALL_HIGH]), 1, layer_height=lh, first_layer=0.2)

    def test_a_mirrored_object_keeps_its_tops_up(self):
        mirrored = edit(project([WALL_LOW, WALL_HIGH, ROOF]),
                        {"3D/3dmodel.model": lambda t: t.replace('transform="2 0 0', 'transform="-2 0 0')})
        for data in (project([WALL_LOW, WALL_HIGH, ROOF]), mirrored):
            row = {f["slot"]: f for f in paint.examine(data, 1)["by_filament"]}[3]
            self.assertEqual((row["top_mm2"], row["bottom_mm2"]), (2.0, 0.0))

    def test_a_copy_on_another_plate_counts_there_only(self):
        def two_items(t):
            return t.replace("</build>", '<item objectid="2" transform="2 0 0 0 2 0 0 0 2 400 100 5"/></build>')

        def two_plates(t):
            return t.replace("</plate></config>", '<metadata key="instance_id" value="0"/></plate><plate><metadata key="plater_id" value="2"/>'
                             '<model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="1"/>'
                             "</model_instance></plate></config>")
        both = edit(project([WALL_LOW, WALL_HIGH, ROOF]), {"3D/3dmodel.model": two_items, "Metadata/model_settings.config": two_plates})
        one = paint.examine(project([WALL_LOW, WALL_HIGH, ROOF]), 1)
        for plate in (1, 2):
            r = paint.examine(both, plate)
            self.assertEqual((r["triangles"], r["area_mm2"]), (one["triangles"], one["area_mm2"]), plate)

    def test_parts_share_a_file_and_only_printed_parts_count(self):
        # as the slicers write an object of several parts: one <object> per part in the object's file,
        # one component each. Part 3 prints in filament 2 of its own; part 4 is a modifier.
        def more_objects(t):
            a, b = t.index('<object id="1"'), t.index("</resources>")
            return t[:b] + t[a:b].replace('<object id="1"', '<object id="3"') + t[a:b].replace('<object id="1"', '<object id="4"') + t[b:]

        def more_components(t):
            extra = "".join(f'<component p:path="/3D/Objects/object_1.model" objectid="{i}" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>' for i in (3, 4))
            return t.replace("</components>", extra + "</components>")

        def more_parts(t):
            return t.replace("</part>", '</part><part id="3" subtype="normal_part"><metadata key="extruder" value="2"/></part>'
                             '<part id="4" subtype="modifier_part"><metadata key="extruder" value="1"/></part>', 1)
        data = edit(project([WALL_LOW, ROOF]), {"3D/Objects/object_1.model": more_objects, "3D/3dmodel.model": more_components,
                                                "Metadata/model_settings.config": more_parts})
        r = paint.examine(data, 1)
        self.assertEqual(r["triangles"], 4)                         # two printed parts of two triangles; the modifier's don't count
        self.assertEqual(r["by_object"], [{"object": "2", "base": 2, "painted": [1], "unpainted_mm2": 2.0},
                                          {"object": "2", "base": 3, "painted": [1], "unpainted_mm2": 2.0}])
        self.assertEqual(r["base_filaments"], [2, 3])

    def test_a_mesh_inside_the_main_model_is_read_as_a_stream(self):
        import tracemalloc
        n = 60_000
        verts = "\n".join(f'<vertex x="{i % 100}" y="{i // 100 % 100}" z="{i % 7}"/>' for i in range(n))
        tris = "\n".join(f'<triangle v1="{i}" v2="{(i + 1) % n}" v3="{(i + 2) % n}" paint_color="4"/>' for i in range(n))
        main = ('<?xml version="1.0"?>\n<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources>'
                f'<object id="2" type="model"><mesh><vertices>\n{verts}\n</vertices><triangles>\n{tris}\n</triangles></mesh></object>'
                '<object id="3" type="model"><mesh><vertices>\n<vertex x="0" y="0" z="0"/>\n<vertex x="1" y="0" z="0"/>\n<vertex x="0" y="1" z="0"/>\n'
                '</vertices><triangles>\n<triangle v1="0" v2="1" v3="2"/>\n</triangles></mesh></object></resources>'
                '<build><item objectid="2" transform="1 0 0 0 1 0 0 0 1 0 0 0"/><item objectid="3"/></build></model>')
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("3D/3dmodel.model", main)
            z.writestr("Metadata/model_settings.config", '<config><object id="2"><metadata key="extruder" value="1"/></object>'
                       '<object id="3"><metadata key="extruder" value="2"/></object><plate><metadata key="plater_id" value="1"/>'
                       '<model_instance><metadata key="object_id" value="2"/></model_instance></plate></config>')
        tracemalloc.start()
        with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as z:
            volumes = paint._meshes_on_plate(z, 1)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        self.assertEqual([(v["object"], v["extruder"]) for v in volumes], [("2", 1)])     # object 3 is on no plate
        self.assertLess(peak, len(main))                             # held whole as a tree it was 12 times the XML
        r = paint.examine(buf.getvalue(), 1)                         # two meshes in one file: each object reads its own
        self.assertEqual((r["triangles"], r["base_filaments"]), (n, [1]))


class PaintRouteTest(unittest.TestCase):
    """The Colors tab asks the server for the paint; it's read in the background, once per file."""

    def setUp(self):
        import importlib
        import json
        import os
        from unittest import mock
        from slicer_optimizer import slicing
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"SLICER_OPT_DATA": str(root / "data")})
        self.env.start()
        self.cache = mock.patch.object(slicing, "CACHE", root / "cache")
        self.cache.start()
        from slicer_optimizer import server
        self.server = importlib.reload(server)
        data = project([(((0, 0, 0), (1, 0, 0), (1, 0, 1)), "4"), (((0, 0, 1), (1, 0, 1), (0, 0, 2)), "8")])
        buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as zin, zipfile.ZipFile(buf, "w") as zout:
            for info in zin.infolist():
                zout.writestr(info, zin.read(info.filename))
            zout.writestr("Metadata/project_settings.config", json.dumps(
                {"layer_height": "0.2", "initial_layer_print_height": "0.2", "printer_settings_id": "X",
                 "filament_settings_id": ["a", "b", "c"], "filament_colour": ["#FFFFFF", "#000000", "#795A4D"],
                 "different_settings_to_system": ["", "", "", "", ""]}))
        self.file = root / "painted.3mf"
        self.file.write_bytes(buf.getvalue())

    def tearDown(self):
        import importlib
        self.cache.stop()
        self.env.stop()
        importlib.reload(self.server)
        self.tmp.cleanup()

    def test_read_in_the_background_then_cached(self):
        import time
        hub = self.server.Hub(start_worker=False)
        app = hub.open(str(self.file))
        self.assertEqual(app.paint.get(1)["status"], "reading")
        t0 = time.time()
        while app.paint.get(1)["status"] == "reading" and time.time() - t0 < 10:
            time.sleep(0.02)
        st = app.paint.get(1)
        self.assertEqual(st["status"], "done")
        self.assertEqual(sorted(f["slot"] for f in st["result"]["by_filament"]), [1, 2])
        self.assertEqual(len(list((Path(self.tmp.name) / "cache" / "paint").glob("paint-*.json"))), 1)
        info = app.project_info()
        self.assertEqual([f["colour"] for f in info["filaments"]], ["#FFFFFF", "#000000", "#795A4D"])


if __name__ == "__main__":
    unittest.main()
