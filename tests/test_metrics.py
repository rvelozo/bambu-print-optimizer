import math
import random
import tempfile
import unittest
from pathlib import Path

from slicer_optimizer import gcode, layers as layers_mod
from slicer_optimizer.layers import outline_areas
from slicer_optimizer.metrics import stiffness_proxy

from .test_gcode import HEADER


def layer(i, z, vol, bbox=(0, 0, 100, 100), h=0.2, outline="bbox", beside=0.0, beside_bbox=None):
    """A layer as layers.build describes it. vol and bbox are the part's own; `beside` is what else
    was printed on the layer (supports, a tower, a brim) and `beside_bbox` how far that reaches."""
    if outline == "bbox":
        outline = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
    return {"index": i, "z": z, "h": h, "part_mm3": vol, "part_bbox": list(bbox), "outline_mm2": outline,
            "volume_mm3": vol + beside, "ext_count": 1, "bbox": list(beside_bbox or bbox)}


def plate(fractions, solid=2000.0, extra=()):
    """A 100 x 100 mm plate of 0.2 mm layers; a solid layer extrudes 100 x 100 x 0.2 mm³."""
    layers = [{"index": 0, "z": 0, "h": 0, "volume_mm3": 0, "part_mm3": 0, "ext_count": 0, "bbox": None,
               "part_bbox": None, "outline_mm2": 0.0}]
    for i, f in enumerate(fractions, start=1):
        layers.append(layer(i, round(0.2 * i, 3), solid * f))
    for j, (vol, bbox) in enumerate(extra, start=len(fractions) + 1):
        layers.append(layer(j, round(0.2 * j, 3), vol, bbox))
    return {"layers": layers}


class StiffnessProxyTest(unittest.TestCase):
    def test_solid_plate_is_100(self):
        self.assertAlmostEqual(stiffness_proxy(plate([1] * 10)), 1.0, places=6)

    def test_sandwich_matches_beam_theory(self):
        # 2 mm plate, 0.6 mm skins, 0.8 mm core at 0 %: I = 2*(0.6^3/12 + 0.6*0.7^2) / (2^3/12)
        got = stiffness_proxy(plate([1, 1, 1, 0, 0, 0, 0, 1, 1, 1]))
        expected = 2 * (0.6 ** 3 / 12 + 0.6 * 0.7 ** 2) / (2 ** 3 / 12)
        self.assertAlmostEqual(got, expected, places=6)

    def test_thick_bridge_layer_reads_as_solid(self):
        # v7 lid: the bridge layer holds ~1.4x a solid layer's plastic
        base = stiffness_proxy(plate([1, 1, 1, 0.14, 0.14, 0.14, 1, 1, 1, 1, 1]))
        bridged = stiffness_proxy(plate([1, 1, 1, 0.14, 0.14, 0.14, 1.4, 1, 1, 1, 1]))
        self.assertAlmostEqual(base, bridged, places=6)
        self.assertGreater(bridged, 0.9)

    def test_a_tall_rib_is_not_part_of_the_slab(self):
        # v7 lid: a 3 mm wide bar above a 100 x 100 plate
        rib = [(30.0, (0, 0, 100, 3))] * 15
        self.assertAlmostEqual(stiffness_proxy(plate([1] * 10, extra=rib)), 1.0, places=6)

    def test_more_infill_is_stiffer_when_most_layers_are_sparse(self):
        # v7 rails: sparse infill in most slab layers. A reference taken from the
        # densest half of the layers was a sparse layer itself and read every density the same.
        got = [stiffness_proxy(plate([1, 1] + [d] * 16 + [1, 1])) for d in (0.1, 0.2, 0.3)]
        self.assertLess(got[0], got[1])
        self.assertLess(got[1], got[2])

    def test_a_slab_layer_without_an_outline_is_not_measured(self):
        p = plate([1] * 10)
        p["layers"][4]["outline_mm2"] = None  # its walls were arcs: no closed loop
        self.assertIsNone(stiffness_proxy(p))

    def test_what_is_printed_beside_the_part_does_not_count(self):
        # A prime tower on every layer filled the sparse layers up to "solid" (100 % whatever the infill).
        sparse = [1, 1] + [0.2] * 16 + [1, 1]
        plain = plate(sparse)
        towered = plate(sparse)
        for l in towered["layers"][1:]:
            l["volume_mm3"] += 5000.0
            l["bbox"] = [0, 0, 160, 100]
        self.assertLess(stiffness_proxy(plain), 0.9)
        self.assertEqual(stiffness_proxy(towered), stiffness_proxy(plain))

    def test_a_wide_brim_does_not_make_the_first_layer_the_slab(self):
        # a 20 mm part with a 5 mm brim: the first layer's footprint was over twice the others',
        # so it alone was the slab and read 100 %
        small = lambda: {"layers": [plate([1])["layers"][0]] + [
            layer(i, round(0.2 * i, 3), 80.0 * f, bbox=(0, 0, 20, 20)) for i, f in enumerate([1, 1, 0.2, 0.2, 0.2, 0.2, 1, 1], start=1)]}
        plain, brimmed = small(), small()
        brimmed["layers"][1].update(volume_mm3=80.0 + 100.0, bbox=[-5, -5, 25, 25])
        self.assertLess(stiffness_proxy(plain), 0.95)
        self.assertEqual(stiffness_proxy(brimmed), stiffness_proxy(plain))

    def test_layers_with_nothing_of_the_part_are_not_the_slab(self):
        p = plate([1] * 10)
        p["layers"].append({**layer(11, 2.2, 0.0), "part_bbox": None, "volume_mm3": 300.0})  # only a tower up here
        self.assertAlmostEqual(stiffness_proxy(p), 1.0, places=6)

    def test_a_slab_with_no_plastic_is_not_measured(self):
        self.assertIsNone(stiffness_proxy(plate([0] * 10)))   # was a division by zero


A = math.pi * 0.875 ** 2   # mm² of 1.75 mm filament
W, H = 0.42, 0.2


def _e(length, w=W):
    return length * w * H / A


def _loop(x0, y0, x1, y1):
    out, px, py = f"G1 X{x0} Y{y0} F6000\n", x0, y0
    for x, y in ((x1, y0), (x1, y1), (x0, y1), (x0, y0)):
        out += f"G1 X{x} Y{y} E{_e(abs(x - px) + abs(y - py)):.5f}\n"
        px, py = x, y
    return out


def _lines(x0, x1, ys, w=W):
    return "".join(f"G1 X{x0} Y{y} F6000\nG1 X{x1} Y{y} E{_e(abs(x1 - x0), w):.5f}\n" for y in ys)


def box_gcode(infill_every=2.0, brim=0.0, skirt=False, supports=False, tower=False, size=20, n_layers=10):
    """A square box, two solid layers bottom and top and sparse lines between, with what a slicer
    may print beside it."""
    g = "M83\n"
    for k in range(n_layers):
        g += f"; CHANGE_LAYER\n; Z_HEIGHT: {H * (k + 1):.2f}\n; LAYER_HEIGHT: {H}\n; LINE_WIDTH: {W}\n"
        if k == 0 and skirt:
            g += "; FEATURE: Skirt\n" + _loop(-3, -3, size + 3, size + 3)
        if k == 0 and brim:
            g += "; FEATURE: Brim\n" + "".join(_loop(-d * W, -d * W, size + d * W, size + d * W) for d in range(1, int(brim / W) + 1))
        g += "; FEATURE: Outer wall\n" + _loop(0, 0, size, size)
        solid = k < 2 or k >= n_layers - 2
        step = W if solid else infill_every
        g += f"; FEATURE: {'Internal solid infill' if solid else 'Sparse infill'}\n" + _lines(
            W, size - W, [round(W + i * step, 3) for i in range(int((size - 2 * W) / step) + 1)])
        if supports:
            g += "; FEATURE: Support\n" + _lines(size + 2, size + 22, range(21)) + "; FEATURE: Support interface\n" + _lines(size + 2, size + 22, [21.5])
        if tower:
            g += "; FEATURE: Prime tower\n" + _lines(size + 30, size + 50, [i * 0.5 for i in range(41)], w=0.5)
    return g + "G1 X0 Y0 F6000\n"


class OnlyThePartsOwnPlasticTest(unittest.TestCase):
    """The proxy through the real reader: supports, a prime tower, a brim and a skirt are printed
    beside the part and must not move it. Before, with sparse lines every 2 mm: plain 81.86 %,
    supports 93.45 %, a tower 100 %, a 5 mm brim 100 %, a skirt 82.62 %."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def proxy(self, **kw):
        p = Path(self.tmp.name) / "box.gcode"
        p.write_text(HEADER + box_gcode(**kw))
        return stiffness_proxy(layers_mod.build(gcode.analyze(p))[0])

    def test_supports_tower_brim_and_skirt_do_not_move_it(self):
        plain = self.proxy()
        self.assertAlmostEqual(plain, 0.8186, places=3)
        for beside in ({"supports": True}, {"tower": True}, {"brim": 5.0}, {"skirt": True},
                       {"supports": True, "tower": True, "brim": 5.0, "skirt": True}):
            self.assertAlmostEqual(self.proxy(**beside), plain, places=9, msg=str(beside))

    def test_less_infill_still_reads_weaker_beside_a_tower(self):
        self.assertLess(self.proxy(infill_every=4.0, tower=True), self.proxy(infill_every=2.0, tower=True))
        self.assertAlmostEqual(self.proxy(infill_every=4.0, tower=True), self.proxy(infill_every=4.0), places=9)



def analysis(layer_segments):
    """A gcode.Analysis with these extrusions: one list of (feature, x0, y0, x1, y1, width) per layer."""
    a = gcode.Analysis()
    for k, segs in enumerate(layer_segments, start=1):
        a.layers.append({"z": 0.2 * k, "h": 0.2})
        for feature, x0, y0, x1, y1, w in segs:
            a.x0.append(x0); a.y0.append(y0); a.x1.append(x1); a.y1.append(y1); a.width.append(w)
            a.feat.append(a._id(a.features, feature)); a.layer.append(k)
    return a


def loop(points, feature="Outer wall", gap=0.06, width=0.0):
    """A closed loop through these corners, ending `gap` mm short of its start (Bambu's seam gap).
    Width 0 by default: the area is then the loop's own."""
    pts = points + [points[0]]
    segs = [(feature, *pts[i], *pts[i + 1], width) for i in range(len(pts) - 1)]
    f, x0, y0, x1, y1, w = segs[-1]
    length = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
    segs[-1] = (f, x0, y0, x1 - (x1 - x0) * gap / length, y1 - (y1 - y0) * gap / length, w)
    return segs


def rect(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


class OutlineAreasTest(unittest.TestCase):
    def test_the_part_edge_is_half_a_line_outside_the_wall(self):
        # 0.4 mm walls: the 10 mm square is 10.4 mm across (+40 mm x 0.2), the 2 mm hole 1.6 (-8 mm x 0.2)
        rings = loop(rect(0, 0, 10, 10), width=0.4, gap=0) + loop(rect(4, 4, 6, 6), width=0.4, gap=0)
        self.assertAlmostEqual(outline_areas(analysis([rings]))[1], (100 + 8) - (4 - 1.6), places=4)

    def test_a_hole_is_taken_out_and_infill_is_ignored(self):
        infill = [("Sparse infill", 1, 1, 9, 9, 0.45), ("Inner wall", 0.5, 0.5, 9.5, 0.5, 0.45)]
        hole = loop(rect(4, 4, 6, 6))
        got = outline_areas(analysis([loop(rect(0, 0, 10, 10)) + infill + hole]))
        self.assertAlmostEqual(got[1], 100 - 4, delta=0.5)  # the seam gap cuts a sliver off each loop
        self.assertEqual(got[0], 0.0)  # before the first layer: nothing printed

    def test_an_island_in_a_hole_counts(self):
        rings = loop(rect(0, 0, 10, 10)) + loop(rect(2, 2, 8, 8)) + loop(rect(4, 4, 6, 6))
        self.assertAlmostEqual(outline_areas(analysis([rings]))[1], 100 - 36 + 4, delta=0.5)

    def test_separate_parts_add_up(self):
        two = loop(rect(0, 0, 10, 10)) + loop(rect(20, 0, 30, 10))
        self.assertAlmostEqual(outline_areas(analysis([two]))[1], 200, delta=0.5)

    def test_an_overhang_stretch_is_part_of_the_loop(self):
        segs = loop(rect(0, 0, 10, 10))
        segs[1] = ("Overhang wall",) + segs[1][1:]  # Bambu tags the part of the loop over air
        self.assertAlmostEqual(outline_areas(analysis([segs]))[1], 100, delta=0.5)

    def test_a_loop_with_a_gap_is_unknown(self):
        segs = loop(rect(0, 0, 10, 10))
        del segs[1]  # an arc (G2/G3) isn't a segment: the loop has a 10 mm hole in it
        got = outline_areas(analysis([loop(rect(0, 0, 10, 10)), segs]))
        self.assertAlmostEqual(got[1], 100, delta=0.5)
        self.assertIsNone(got[2])

    def test_nesting_by_grid_is_the_same_as_asking_every_larger_loop(self):
        # The area inside the loops, even-odd, against the plain way: every loop's first point in
        # every larger loop. Random rectangles, nested, side by side and overlapping, and a panel of holes.
        def plainly(loops):
            shapes = sorted(((abs(sum(p[k - 1][0] * p[k][1] - p[k][0] * p[k - 1][1] for k in range(len(p)))) / 2, p)
                             for p in loops), key=lambda s: -s[0])
            total = 0.0
            for k, (area, p) in enumerate(shapes):
                depth = sum(1 for _, q in shapes[:k] if layers_mod._inside(*p[0], q))
                total += -area if depth % 2 else area
            return total

        rnd = random.Random(7)
        for trial in range(40):
            loops = []
            for _ in range(rnd.randint(1, 60)):
                x, y, w, h = rnd.uniform(0, 80), rnd.uniform(0, 80), rnd.uniform(0.1, 60), rnd.uniform(0.1, 60)
                loops.append(rect(x, y, x + w, y + h))
            self.assertEqual(layers_mod._enclosed(loops), plainly(loops), trial)
        panel = [rect(0, 0, 151, 151)] + [rect(1 + 3 * i, 1 + 3 * j, 3 + 3 * i, 3 + 3 * j) for i in range(50) for j in range(50)]
        self.assertEqual(layers_mod._enclosed(panel), 151 * 151 - 2500 * 4)
        self.assertEqual(layers_mod._enclosed(panel), plainly(panel))
        self.assertEqual(layers_mod._enclosed([]), 0.0)
        self.assertEqual(layers_mod._enclosed([[(1, 1), (1, 1)], [(1, 1), (1, 1)]]), 0.0)   # no extent at all


if __name__ == "__main__":
    unittest.main()
