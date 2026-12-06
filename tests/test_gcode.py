import gzip
from array import array
import hashlib
import math
import os
import tempfile
import unittest
from pathlib import Path

from slicer_optimizer import slicing, gcode, layers
from . import check_time_model

HEADER = """; HEADER_BLOCK_START
; total filament length [mm] : 10.0
; filament: 1
; HEADER_BLOCK_END
; CONFIG_BLOCK_START
; machine_max_speed_x = 1000,1000
; machine_max_speed_y = 1000,1000
; machine_max_speed_z = 20,20
; machine_max_speed_e = 30,30
; machine_max_acceleration_x = 20000,20000
; machine_max_acceleration_y = 20000,20000
; machine_max_acceleration_z = 500,500
; machine_max_acceleration_e = 5000,5000
; machine_max_acceleration_extruding = 20000,20000
; machine_max_acceleration_retracting = 5000,5000
; machine_max_acceleration_travel = 10000,10000
; machine_max_jerk_x = 9,9
; machine_max_jerk_y = 9,9
; machine_max_jerk_z = 3,3
; machine_max_jerk_e = 2.5,2.5
; filament_diameter = 1.75
; filament_max_volumetric_speed = 16
; machine_load_filament_time = 26
; machine_prepare_compensation_time = 370
; CONFIG_BLOCK_END
"""


def write(tmp, body: str) -> Path:
    p = Path(tmp) / "t.gcode"
    p.write_text(HEADER + body)
    return p


class PlannerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_single_long_move_is_a_trapezoid(self):
        # 100 mm at 100 mm/s with 1000 mm/s² starting and ending at the 9 mm/s jerk speed
        body = "M83\nM204 S1000\n; CHANGE_LAYER\n; FEATURE: Outer wall\nG1 X0 Y0 F6000\nG1 X100 Y0 E1 F6000\nG1 X100 Y0.0001 F6000\n"
        a = gcode.analyze(write(self.tmp.name, body))
        v, j, acc = 100.0, 9.0, 1000.0
        expected = 2 * (v - j) / acc + (100 - 2 * (v * v - j * j) / (2 * acc)) / v
        self.assertAlmostEqual(a.time_by_feature()["Outer wall"], expected, places=3)

    def test_travel_is_booked_as_undefined_and_travel(self):
        body = "M83\n; CHANGE_LAYER\n; FEATURE: Outer wall\nG1 X10 Y0 F6000\nG1 X20 Y0 E0.5\nG1 X40 Y0\nG1 X40 Y1\n"
        a = gcode.analyze(write(self.tmp.name, body))
        t = a.time_by_feature()
        self.assertGreater(t["Undefined"], 0)
        self.assertAlmostEqual(t["Travel"], t["Undefined"], places=6)
        self.assertGreater(t["Outer wall"], 0)

    def test_dwell_needs_two_queued_blocks(self):
        # A dwell with fewer than two blocks queued waits for later blocks; at the
        # end of the file it is dropped, as in Bambu Studio.
        a = gcode.analyze(write(self.tmp.name, "M83\nG1 X10 F6000\nM400 S180\n"))
        self.assertLess(a.total_s, 1.0)
        b = gcode.analyze(write(self.tmp.name, "M83\nG1 X10 F6000\nG1 X20\nG1 X30\nM400 S180\nG1 X40\nG1 X50\n"))
        self.assertGreater(b.total_s, 180)

    def test_g29_counts_only_inside_m622_j1(self):
        outside = gcode.analyze(write(self.tmp.name, "M83\nG1 X10 F6000\nG1 X20\nG29 A1\nG1 X30\nG1 X40\n"))
        inside = gcode.analyze(write(self.tmp.name, "M83\nG1 X10 F6000\nG1 X20\nM622 J1\nG29 A1\nM623\nG1 X30\nG1 X40\n"))
        # the dwell also flushes the planner queue, so the move before it ends at a stop (+8 ms)
        self.assertAlmostEqual(inside.total_s - outside.total_s, 370, delta=0.05)

    def test_first_filament_load_is_flush(self):
        a = gcode.analyze(write(self.tmp.name, "M83\nG1 X10 F6000\nG1 X20\nT0\nT0\nG1 X30\nG1 X40\nT65535\n"))
        self.assertAlmostEqual(a.time_by_feature().get("Flush", 0), 26, places=3)

    def test_floating_vertical_shell_counts_as_internal_solid_infill(self):
        body = "M83\n; CHANGE_LAYER\n; FEATURE: Floating vertical shell\nG1 X0 Y0 F6000\nG1 X10 Y0 E0.2\nG1 X10 Y1\n"
        a = gcode.analyze(write(self.tmp.name, body))
        self.assertIn("Internal solid infill", a.time_by_feature())
        self.assertIn("Floating vertical shell", a.features)

    def test_layer_data_preserves_time_and_merges_collinear(self):
        body = ("M83\n; CHANGE_LAYER\n; Z_HEIGHT: 0.2\n; LAYER_HEIGHT: 0.2\n; FEATURE: Outer wall\n; LINE_WIDTH: 0.45\n"
                "G1 X0 Y0 F6000\nG1 X5 Y0 E0.2\nG1 X10 Y0 E0.2\nG1 X10 Y5 E0.2\nG1 X10 Y5.1\n")
        a = gcode.analyze(write(self.tmp.name, body))
        an, blob = layers.build(a)
        self.assertEqual(an["segments"]["raw"], 3)
        self.assertEqual(an["segments"]["merged"], 2)
        self.assertAlmostEqual(sum(l["time_s"] for l in an["layers"]), an["total_s"], places=3)
        self.assertEqual(len(blob) % 4, 0)


class TotalPrecisionTest(unittest.TestCase):
    """Bambu Studio's total was a single-precision sum up to 02.08 (TimeMachine::time, a float) and
    is a double from 02.09 on; the sums per feature stayed single precision. bambu_total_s follows
    the version in the G-code's header."""

    # 100,000 s of dwell, then 4,000 moves of 5 ms: next to that total a float steps by 7.8 ms,
    # so each move is rounded up to a whole step and the single-precision sum runs 12 s ahead
    BODY = "M83\nG1 X10 F6000\nG1 X20\nG1 X30\nM400 S100000\nG1 X40\nG1 X50\n" + "G1 X50.1\nG1 X50\n" * 2000

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def analyze(self, version):
        head = HEADER if version is None else HEADER.replace(
            "; HEADER_BLOCK_START\n", f"; HEADER_BLOCK_START\n; BambuStudio {version}\n")
        p = Path(self.tmp.name) / "t.gcode"
        p.write_text(head + self.BODY)
        return gcode.analyze(p)

    def test_single_precision_up_to_02_08(self):
        for version in ("02.08.02.61", "02.08.04.57", None, "not a version"):
            a = self.analyze(version)
            self.assertGreater(abs(a.bambu_total_s - a.total_s), 5, version)

    def test_double_from_02_09_on(self):
        for version in ("02.09.02.62", "02.10.00.01", "03.00.00.00"):
            a = self.analyze(version)
            self.assertEqual(a.slicer_version[:2], tuple(int(x) for x in version.split(".")[:2]))
            # each block's time is still a float before it is added (TimeBlock::time())
            self.assertAlmostEqual(a.bambu_total_s, a.total_s, delta=0.01, msg=version)

    def test_the_sums_per_feature_stay_single_precision(self):
        old, new = self.analyze("02.08.02.61"), self.analyze("02.09.02.62")
        self.assertEqual(old.time_by_feature(bambu=True), new.time_by_feature(bambu=True))
        self.assertGreater(abs(new.time_by_feature(bambu=True)["Undefined"] - new.time_by_feature()["Undefined"]), 5)
        self.assertEqual(old.total_s, new.total_s)


class ArcTest(unittest.TestCase):
    """G2/G3 extrusion (arc fitting, on in Bambu's default process) recorded as chords of each arc."""

    # a 10 mm radius outer wall loop as two half circles, counter-clockwise from (10, 0)
    LOOP = ("M83\n; CHANGE_LAYER\n; Z_HEIGHT: 0.2\n; LAYER_HEIGHT: 0.2\n; FEATURE: Outer wall\n; LINE_WIDTH: 0.45\n"
            "G1 X10 Y0 F6000\nG3 X-10 Y0 I-10 J0 E0.6\nG3 X10 Y0 I10 J0 E0.6\nG1 X10 Y1\n")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def chords(self, a):
        return [((a.x0[i], a.y0[i]), (a.x1[i], a.y1[i])) for i in range(len(a.x0))]

    def test_arcs_are_chords_with_their_extrusion_and_time(self):
        a = gcode.analyze(write(self.tmp.name, self.LOOP))
        n = len(a.x0)
        self.assertGreater(n, 20)                      # chords of the arc, not one per G2/G3
        self.assertAlmostEqual(a.extruded_mm, 1.2, places=9)
        self.assertAlmostEqual(sum(a.volume), 1.2 * math.pi * 0.875 ** 2, delta=1e-5)
        segs = self.chords(a)
        self.assertEqual(segs[0][0], (10.0, 0.0))
        self.assertEqual(segs[-1][1], (10.0, 0.0))     # the loop closes exactly
        self.assertTrue(all(segs[i][1] == segs[i + 1][0] for i in range(n - 1)))
        for p, q in segs:
            self.assertAlmostEqual(math.hypot(*q), 10, delta=1e-5)
            mid = math.hypot((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
            self.assertLessEqual(10 - mid, gcode.ARC_CHORD_MM + 1e-5)
        first = n // 2                                 # both arcs are half circles: as many chords each
        self.assertTrue(all(q[1] >= -1e-5 for _, q in segs[:first]))   # G3 from (10, 0) passes over (0, 10)
        self.assertEqual(set(a.feat), {a.features.index("Outer wall")})
        self.assertEqual({round(w, 4) for w in a.width}, {0.45})
        self.assertEqual({round(h, 4) for h in a.height}, {0.2})
        self.assertEqual(set(a.speed), {100.0})
        self.assertEqual(set(a.layer), {1})
        self.assertEqual((list(a.seam_x), list(a.seam_y)), ([10.0], [0.0]))
        # each arc's block time, split evenly over its chords; nothing else extrudes
        self.assertAlmostEqual(sum(a.time), a.moves_time[gcode.EXTRUDE], places=6)
        self.assertAlmostEqual(min(a.time[:first]), max(a.time[:first]), places=9)
        self.assertAlmostEqual(min(a.time[first:]), max(a.time[first:]), places=9)

    def test_outline_closes_through_arcs(self):
        a = gcode.analyze(write(self.tmp.name, self.LOOP))
        expected = math.pi * 10 ** 2 + 2 * math.pi * 10 * 0.45 / 2   # inside the centre line, plus half a line width
        self.assertAlmostEqual(layers.outline_areas(a)[1], expected, delta=0.001 * expected)
        an, _ = layers.build(a)
        self.assertIsNotNone(an["layers"][1]["outline_mm2"])
        self.assertAlmostEqual(an["extruded_mm"], 1.2, places=3)

    def test_g2_turns_clockwise_and_g3_counter_clockwise(self):
        start = "M83\n; CHANGE_LAYER\n; FEATURE: Outer wall\n; LINE_WIDTH: 0.45\nG1 X10 Y0 F6000\n"
        cw = gcode.analyze(write(self.tmp.name, start + "G2 X0 Y-10 I-10 J0 E0.3\n"))   # a quarter, below
        ccw = gcode.analyze(write(self.tmp.name, start + "G3 X0 Y-10 I-10 J0 E0.3\n"))  # three quarters, over the top
        length = lambda a: sum(math.dist(p, q) for p, q in self.chords(a))
        self.assertAlmostEqual(length(cw), math.pi * 10 / 2, delta=0.01)
        self.assertAlmostEqual(length(ccw), 3 * math.pi * 10 / 2, delta=0.01)
        self.assertTrue(all(q[0] >= -1e-5 and q[1] <= 1e-5 for _, q in self.chords(cw)))
        self.assertAlmostEqual(max(q[1] for _, q in self.chords(ccw)), 10, delta=0.01)
        for a in (cw, ccw):
            self.assertAlmostEqual(a.extruded_mm, 0.3, places=9)
            self.assertEqual(self.chords(a)[-1][1], (0.0, -10.0))


MULTI_HEADER = HEADER.replace("; total filament length [mm] : 10.0\n; filament: 1\n",
                              "; total filament length [mm] : 24332.61,1454.35,1599.20\n"
                              "; total filament weight [g] : 72.57,4.34,4.77\n; filament: 1,6,7\n").replace(
    "; filament_max_volumetric_speed = 16\n",
    "; filament_max_volumetric_speed = 12,12,12,12,12,18,12\n; filament_cost = 20,20,20,20,20,30,25\n"
    '; filament_settings_id = "PLA A";"PLA A";"PLA A";"PLA A";"PLA A";"PETG B";"PLA A"\n'
    "; filament_type = PLA;PLA;PLA;PLA;PLA;PETG;PLA\n; machine_unload_filament_time = 31\n")

CHANGE = """T5
;VG1 E4 F299
; VFLUSH_START
;VG1 E41.5 F299
SYNC T10
; VFLUSH_END
"""


class MultiFilamentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def run_body(self, body):
        p = Path(self.tmp.name) / "m.gcode"
        p.write_text(MULTI_HEADER + body)
        return gcode.analyze(p)

    def walls(self, middle=""):
        return ("M83\n; CHANGE_LAYER\n; FEATURE: Outer wall\nG1 X0 Y0 F6000\nG1 X10 Y0 E0.5\n" + middle +
                "G1 X20 Y0 E0.5 F6000\nG1 X30 Y0 E0.5\nG1 X30 Y1\n")  # F: a ;VG1 F299 is modal, as in Bambu

    def test_header_lists_one_value_per_filament(self):
        a = self.run_body(self.walls())
        self.assertAlmostEqual(a.header["filament_mm"], 24332.61 + 1454.35 + 1599.20, places=6)
        self.assertEqual(a.header["filament_g_each"], [72.57, 4.34, 4.77])

    def test_tool_change_flush_sync_and_virtual_moves(self):
        base = self.run_body(self.walls("T0\n"))     # the first filament: load time only
        changed = self.run_body(self.walls("T0\n" + CHANGE))
        f0 = base.time_by_feature()["Flush"]
        f1 = changed.time_by_feature()["Flush"]
        flush_move = 41.5 / (299 / 60)                  # E-only, starts and ends at the E jerk speed
        self.assertAlmostEqual(f0, 26, places=3)
        self.assertAlmostEqual(f1 - f0, 31 + 26 + 10 + flush_move, delta=0.01)
        # the de-retract before VFLUSH_START belongs to the feature being printed
        wall_extra = changed.time_by_feature()["Outer wall"] - base.time_by_feature()["Outer wall"]
        self.assertAlmostEqual(wall_extra, 4 / (299 / 60), delta=0.01)

    def test_sync_with_another_role_is_not_flush(self):
        a = self.run_body(self.walls("SYNC T7 R0\n"))
        b = self.run_body(self.walls())
        self.assertAlmostEqual(a.total_s - b.total_s, 7, delta=0.01)
        self.assertEqual(a.time_by_feature().get("Flush", 0.0), 0.0)

    def test_filament_info_and_cost_per_filament(self):
        from slicer_optimizer import metrics
        a = self.run_body(self.walls())
        fil = layers.filament_info(a)
        self.assertEqual([f["slot"] for f in fil["filaments"]], [1, 6, 7])
        self.assertTrue(fil["caps_differ"])
        self.assertIsNone(fil["max_flow"])              # no single cap to compare against
        self.assertEqual(fil["name"], "PLA A + PETG B")

        class Res:
            grams = 72.57 + 4.34 + 4.77
            filament_g = {1: 72.57, 6: 4.34, 7: 4.77}
        self.assertAlmostEqual(metrics.filament_cost(Res, fil), (72.57 * 20 + 4.34 * 30 + 4.77 * 25) / 1000, places=9)
        an, _ = layers.build(a)
        self.assertIsNone(an["flow"]["cap"])
        self.assertEqual(an["flow"]["near_cap_s"], 0)


ORCA_HEAD = """; HEADER_BLOCK_START
; generated by Snapmaker Orca 2.4.2 on 2026-12-04 at 10:00:00
; total layer number: 2
; HEADER_BLOCK_END

"""
ORCA_TAIL = """; filament used [mm] = 1.50, 0.00, 0.80
; filament used [g] = 0.00, 0.00, 0.00
; total filament used [g] = 0.01
; total filament change = 2
; total layers count = 2
; estimated printing time (normal mode) = 1m 5s

; CONFIG_BLOCK_START
; gcode_flavor = klipper
; machine_max_speed_x = 500,200
; machine_max_speed_y = 500,200
; machine_max_speed_z = 20,20
; machine_max_speed_e = 30,30
; machine_max_acceleration_x = 20000,20000
; machine_max_acceleration_y = 20000,20000
; machine_max_acceleration_z = 500,500
; machine_max_acceleration_e = 5000,5000
; machine_max_acceleration_extruding = 20000,20000
; machine_max_acceleration_retracting = 5000,5000
; machine_max_acceleration_travel = 9000,9000
; machine_max_jerk_x = 9,9
; machine_max_jerk_y = 9,9
; machine_max_jerk_z = 3,3
; machine_max_jerk_e = 2.5,2.5
; machine_tool_change_time = 5
; machine_load_filament_time = 0
; machine_unload_filament_time = 0
; filament_diameter = 1.75,1.75,1.75
; CONFIG_BLOCK_END
"""


class SnapmakerOrcaTest(unittest.TestCase):
    """G-code the way Snapmaker Orca writes it: its tags, its settings after the moves, Klipper's
    acceleration command and a fixed time per tool change (machine_tool_change_time)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def run_body(self, body, gz=False):
        p = Path(self.tmp.name) / ("o.gcode.gz" if gz else "o.gcode")
        text = ORCA_HEAD + body + ORCA_TAIL
        if gz:
            with gzip.open(p, "wt") as f:
                f.write(text)
        else:
            p.write_text(text)
        return gcode.analyze(p)

    BODY = (";TYPE:Custom\nM83\nT2\nG1 X0 Y0 F6000\n"           # start G-code picks tool 2 (not a change)
            ";LAYER_CHANGE\n;Z:0.25\n;HEIGHT:0.25\n;TYPE:Outer wall\n;WIDTH:0.42\n"
            "SET_VELOCITY_LIMIT ACCEL=1000 ACCEL_TO_DECEL=500\n"
            "G1 X100 Y0 E1 F6000\nG1 X100 Y10 E0.1\n"
            "T0\n"                                                  # a change: 5 s
            ";TYPE:Prime tower\n;WIDTH:0.5\nG1 X100 Y20 E0.2\n"
            ";LAYER_CHANGE\n;Z:0.45\n;HEIGHT:0.2\n;TYPE:Inner wall\n;WIDTH:0.45\n"
            "G1 X0 Y20 E0.1\nT2\nG1 X0 Y30 E0.1\nG1 X0 Y40 E0.1\n")

    def test_tags_layers_widths_tools_and_settings_from_the_end(self):
        a = self.run_body(self.BODY)
        self.assertEqual(a.producer, "orca")
        self.assertEqual(a.config["machine_tool_change_time"], "5")      # read from the tail, before the moves
        self.assertEqual(len(a.layers) - 1, 2)
        self.assertEqual([round(l["z"], 2) for l in a.layers[1:]], [0.25, 0.45])
        feats = [a.features[f] for f in a.feat]
        self.assertEqual(feats, ["Outer wall", "Outer wall", "Prime tower", "Inner wall", "Inner wall", "Inner wall"])
        self.assertEqual([round(w, 2) for w in a.width], [0.42, 0.42, 0.5, 0.45, 0.45, 0.45])
        self.assertEqual(list(a.tool), [2, 2, 0, 0, 2, 2])
        self.assertEqual(a.tool_changes, 2)                              # T2 -> T0 -> T2; the first pick isn't one
        self.assertEqual(a.header["tool_changes"], 2)
        self.assertEqual(a.header["time"], 65)
        self.assertEqual(a.header["filament_mm_each"], [1.5, 0.0, 0.8])

    def test_tool_change_time_and_klipper_acceleration(self):
        a = self.run_body(self.BODY)
        # T2 at the start comes from tool 0, but with fewer than two queued moves Orca drops its time
        self.assertAlmostEqual(a.time_by_feature()[gcode.TOOL_CHANGE_ROLE], 10.0, places=6)
        # 100 mm at 100 mm/s with SET_VELOCITY_LIMIT ACCEL=1000 (ACCEL_TO_DECEL isn't read)
        slow = self.run_body(self.BODY)
        fast = self.run_body(self.BODY.replace("ACCEL=1000", "ACCEL=20000"))
        self.assertGreater(slow.time_by_feature()["Outer wall"], fast.time_by_feature()["Outer wall"] + 0.05)
        # Klipper has no travel limit of its own: travel accelerates at the extruding limit (20000),
        # not machine_max_acceleration_travel (9000), as with Marlin 2
        travel = ";TYPE:Custom\nM83\nG1 X0 Y0 F30000\nG1 X200 Y0\nG1 X200 Y1\n"
        klipper = self.run_body(travel)
        marlin2 = Path(self.tmp.name) / "m2.gcode"
        marlin2.write_text(ORCA_HEAD + travel + ORCA_TAIL.replace("gcode_flavor = klipper", "gcode_flavor = marlin2"))
        self.assertLess(klipper.total_s, gcode.analyze(marlin2).total_s)

    def test_gzip_reads_the_same(self):
        self.assertAlmostEqual(self.run_body(self.BODY).total_s, self.run_body(self.BODY, gz=True).total_s, places=9)

    def test_where_each_filaments_plastic_goes(self):
        body = (";TYPE:Custom\nM83\nT0\nG1 X0 Y0 F6000\nG1 X5 Y0 E0.1\n"           # priming line: "other"
                ";LAYER_CHANGE\n;Z:0.2\n;HEIGHT:0.2\n;TYPE:Outer wall\n;WIDTH:0.42\nG1 X10 Y0 E1\n"
                ";TYPE:Support\nG1 X10 Y5 E0.5\nT1\n;TYPE:Prime tower\nG1 X20 Y5 E2\n"
                ";TYPE:Outer wall\nG1 X20 Y10 E0.25\n"
                ";LAYER_CHANGE\n;Z:0.4\n;HEIGHT:0.2\n;TYPE:Outer wall\nG1 X10 Y10 E1\nT0\n"
                ";TYPE:Prime tower\nG1 X10 Y20 E0.3\n;TYPE:Outer wall\nG1 X0 Y20 E1\n")
        a = self.run_body(body.replace("; total filament change = 2", ""))
        an, blob = layers.build(a)
        area = math.pi * (1.75 / 2) ** 2 / 1000 * 1.24       # mm of filament to g at the default density (rounded to mg)
        use = {f["slot"]: f for f in an["filaments"]["by_filament"]}
        self.assertAlmostEqual(use[1]["part_g"], (1 + 1) * area, delta=0.0006)
        self.assertAlmostEqual(use[1]["support_g"], 0.5 * area, delta=0.0006)
        self.assertAlmostEqual(use[1]["tower_g"], 0.3 * area, delta=0.0006)
        self.assertAlmostEqual(use[1]["other_g"], 0.1 * area, delta=0.0006)
        self.assertAlmostEqual(use[2]["tower_g"], 2 * area, delta=0.0006)
        self.assertEqual((use[1]["layers"], use[2]["layers"]), (2, 2))
        # filament 2 put 2 mm on the tower and 0.25 in the part on layer 1, then 1 in the part on layer 2
        self.assertEqual(use[2]["visits_more_tower_than_part"], 1)
        self.assertEqual([v["tool"] for v in an["layers"][1]["visits"]], [0, 1])
        self.assertEqual([v["tool"] for v in an["layers"][2]["visits"]], [1, 0])
        self.assertEqual(an["filaments"]["tool_changes"], 2)
        # every segment carries its tool, as the last of its ext_fields
        self.assertEqual(an["ext_fields"][-1], "tool")
        stride = len(an["ext_fields"])
        floats = array("f")
        floats.frombytes(blob[an["layers"][1]["ext_offset"] * 4:(an["layers"][1]["ext_offset"] + an["layers"][1]["ext_count"] * stride) * 4])
        self.assertEqual([int(floats[k * stride + stride - 1]) for k in range(an["layers"][1]["ext_count"])], [0, 0, 1, 1])

    def test_bambu_gcode_keeps_bambus_estimator(self):
        self.assertEqual(gcode.producer(write(self.tmp.name, "M83\n")), "bambu")


V7 = Path(os.environ.get("SLICER_OPT_V7", "/nonexistent/gaveta_painel_v7.3mf"))
# a project whose plates 1 and 2 print in 3 and 2 filaments (AMS changes and flushes)
CIRCLE = Path(os.environ.get("SLICER_OPT_CIRCLE", "/nonexistent/circle.3mf"))
SLOW = os.environ.get("SLICER_OPT_SLOW") == "1"


class MatchesBambuStudio(unittest.TestCase):
    """The ported estimator against result.json for the same G-code.

    Bambu Studio adds block times up in single precision; compared that way
    (bambu_total_s, time_by_feature(bambu=True)) the model matches it to within
    0.004 % of the total and 0.03 % per feature on every plate measured, with
    02.08.04.57 and 02.08.02.61. The exact sums differ from Bambu's by up to 26 s
    (v7 panel outer walls). Slices come from the installed Bambu Studio.
    """

    def check(self, project, plate, single_filament=True, slow=False):
        if not (slicing.cli_path().exists() and project.exists()):
            self.skipTest(f"needs Bambu Studio and {project.name}")
        data = project.read_bytes()
        folder = slicing.CACHE / "slices" / f"{hashlib.sha256(data).hexdigest()[:24]}-p{plate}-{slicing.studio_version()}"
        if slow and not SLOW and not (folder / "result.json").exists():
            self.skipTest("set SLICER_OPT_SLOW=1 to slice the panel")
        return check_time_model(self, slicing.slice_bytes(data, plate).folder, plate, single_filament)

    def test_lid(self):
        self.check(V7, 1)

    def test_rails(self):
        self.check(V7, 2)

    def test_panel(self):
        a, entry = self.check(V7, 3, slow=True)
        # the exact sum is larger: Bambu's single-precision sums drop part of the tiny grid moves
        self.assertGreater(a.time_by_feature()["Outer wall"] - entry["feature_type_times"]["Outer wall"], 20)

    def test_three_filaments(self):
        a, entry = self.check(CIRCLE, 1, single_filament=False)
        self.assertEqual(a.header["filament"], "1,6,7")
        self.assertEqual(len(a.header["filament_mm_each"]), 3)

    def test_two_filaments_with_flushes(self):
        # each change: 26 s load + 31 s unload, 116.41 mm virtual flush at F299 and SYNC T10
        a, entry = self.check(CIRCLE, 2, single_filament=False)
        self.assertAlmostEqual(a.time_by_feature(bambu=True)["Flush"], entry["feature_type_times"]["Flush"], delta=0.05)

    def test_arcs_are_in_the_toolpaths(self):
        # arc fitting is on in this project: 5427 of plate 1's 27385 mm of filament go into G2/G3 moves
        if not (slicing.cli_path().exists() and CIRCLE.exists()):
            self.skipTest(f"needs Bambu Studio and {CIRCLE.name}")
        a = gcode.analyze(slicing.slice_bytes(CIRCLE.read_bytes(), 1).folder / "plate_1.gcode.gz")
        self.assertAlmostEqual(a.extruded_mm, a.header["filament_mm"], delta=0.02)  # no flushed filament on plate 1
        outlines = layers.outline_areas(a)
        self.assertEqual([k for k in set(a.layer) if outlines[k] is None], [])


if __name__ == "__main__":
    unittest.main()
