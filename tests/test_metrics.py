import unittest

from slicer_optimizer import gcode
from slicer_optimizer.layers import outline_areas
from slicer_optimizer.metrics import stiffness_proxy


def layer(i, z, vol, bbox=(0, 0, 100, 100), h=0.2, outline="bbox"):
    if outline == "bbox":
        outline = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
    return {"index": i, "z": z, "h": h, "volume_mm3": vol, "ext_count": 1, "bbox": list(bbox), "outline_mm2": outline}


def plate(fractions, solid=2000.0, extra=()):
    """A 100 x 100 mm plate of 0.2 mm layers; a solid layer extrudes 100 x 100 x 0.2 mm³."""
    layers = [{"index": 0, "z": 0, "h": 0, "volume_mm3": 0, "ext_count": 0, "bbox": None, "outline_mm2": 0.0}]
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


if __name__ == "__main__":
    unittest.main()
