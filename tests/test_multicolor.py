"""The Colors tab's planning: what's worth slicing, what test prints allow, what gets recommended."""

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from slicer_optimizer import calibration, multicolor, testplate
from slicer_optimizer.project3mf import BASE_FILAMENT, Change, Project, ProjectError
from tests.fixtures import U1_SETTINGS, make_project

P = "Snapmaker U1 (0.4 nozzle)"
WHITE, TAN, BLACK, BROWN = (calibration.filament_id("PLA @U1", c) for c in ("#FFFFFF", "#BF9573", "#1C1A18", "#795A4D"))
DEPTH = "mmu_segmented_region_max_width"
INTER = "mmu_segmented_region_interlocking_depth"


def owl_ctx(**over):
    """A plate like the painted owl: four filaments, brown inside, painted all over, a prime tower."""
    ctx = {"plate": 1, "printer": P, "objects": ["2"], "base": 4, "painted": [1, 2, 3, 4], "surfaces": [1, 2, 3],
           "filament_ids": {1: WHITE, 2: TAN, 3: BLACK, 4: BROWN}, "unpainted_mm2": 0.0, "base_candidates": [4, 2],
           "current": {DEPTH: "0", "prime_volume": "45", "wipe_tower_wall_type": "rib", "enable_prime_tower": "1",
                       "mmu_segmented_region_interlocking_depth": "0"},
           "per_object": [], "purge_floor": 15.0, "tower": True, "tool_changes": 1756}
    ctx.update(over)
    return ctx


def values(cands, key):
    return [c["value"] for c in cands if c["key"] == key]


class Candidates(unittest.TestCase):
    def test_the_owl(self):
        cands, skipped = multicolor.candidates(owl_ctx())
        self.assertEqual(values(cands, DEPTH), ["1", "2", "3"])
        self.assertEqual(values(cands, "prime_volume"), ["30", "20", "15"])
        core = [c for c in cands if c["key"] == BASE_FILAMENT]
        self.assertEqual([c["value"] for c in core], ["2"])
        self.assertEqual(core[0]["with"], {DEPTH: "2"})   # a core only matters with a color depth
        self.assertEqual(core[0]["changes"], [{"key": DEPTH, "value": "2", "object_id": None},
                                              {"key": BASE_FILAMENT, "value": "2", "object_id": "2"}])
        why = {(s["key"], s["value"]): s["why"] for s in skipped}
        self.assertIn("minimal purge", why[("prime_volume", "10")])
        for key in ("wipe_tower_wall_type", "enable_prime_tower", "mmu_segmented_region_interlocking_depth"):
            self.assertIn((key, None), why)               # off unless asked for

    def test_asking_for_an_adjustment_that_is_off_by_default(self):
        cands, _ = multicolor.candidates(owl_ctx(), {"enable_prime_tower", "mmu_segmented_region_interlocking_depth"})
        self.assertEqual(values(cands, "enable_prime_tower"), ["0"])
        inter = [c for c in cands if c["key"] == "mmu_segmented_region_interlocking_depth"]
        self.assertEqual(inter[0]["with"], {DEPTH: "2"})

    def test_a_limited_depth_tries_the_others_and_no_limit(self):
        cands, _ = multicolor.candidates(owl_ctx(current={**owl_ctx()["current"], DEPTH: "2"}))
        self.assertEqual(values(cands, DEPTH), ["1", "3", "0"])

    def test_unpainted_surface_keeps_the_core(self):
        cands, skipped = multicolor.candidates(owl_ctx(unpainted_mm2=120.0))
        self.assertEqual(values(cands, BASE_FILAMENT), [])
        self.assertTrue(any(s["key"] == BASE_FILAMENT and "120 mm²" in s["why"] for s in skipped))

    def test_objects_with_different_filaments_keep_theirs(self):
        cands, skipped = multicolor.candidates(owl_ctx(base=None))
        self.assertEqual(values(cands, BASE_FILAMENT), [])

    def test_no_tower_no_prime_volume(self):
        cands, skipped = multicolor.candidates(owl_ctx(tower=False))
        self.assertEqual(values(cands, "prime_volume"), [])
        self.assertTrue(any(s["key"] == "prime_volume" and "no prime tower" in s["why"] for s in skipped))

    def test_one_color_nothing_to_limit(self):
        cands, _ = multicolor.candidates(owl_ctx(painted=[4], surfaces=[]))
        self.assertEqual(values(cands, DEPTH), [])

    def test_objects_that_set_the_depth_themselves_are_changed_one_by_one(self):
        cands, _ = multicolor.candidates(owl_ctx(objects=["2", "4"], per_object=[DEPTH], current={DEPTH: None}))
        self.assertEqual(values(cands, DEPTH), ["1", "2", "3", "0"])
        self.assertEqual([c["object_id"] for c in cands[0]["changes"]], ["2", "4"])


class Proven(unittest.TestCase):
    def records(self):
        r = [{"kind": "color_depth", "printer": P, "surface": s, "base": BROWN, "value": 2.0, "verdict": "good"}
             for s in (WHITE, TAN, BLACK)]
        r += [{"kind": "prime_volume", "printer": P, "surface": s, "base": None, "value": 15.0, "verdict": "good"}
              for s in (WHITE, TAN, BLACK, BROWN)]
        return r

    def test_nothing_recorded(self):
        ctx = owl_ctx()
        self.assertEqual(multicolor.is_proven(DEPTH, "2", ctx, []), (False, "needs a test print at 2 mm"))
        self.assertEqual(multicolor.is_proven(DEPTH, "0", ctx, []), (True, ""))
        self.assertFalse(multicolor.is_proven("prime_volume", "15", ctx, [])[0])
        self.assertTrue(multicolor.is_proven("prime_volume", "45", ctx, [])[0])   # the file's own

    def test_recorded(self):
        ctx, r = owl_ctx(), self.records()
        self.assertTrue(multicolor.is_proven(DEPTH, "2", ctx, r)[0])
        self.assertTrue(multicolor.is_proven(DEPTH, "3", ctx, r)[0])
        self.assertFalse(multicolor.is_proven(DEPTH, "1", ctx, r)[0])
        self.assertTrue(multicolor.is_proven("prime_volume", "15", ctx, r)[0])
        self.assertTrue(multicolor.is_proven("prime_volume", "20", ctx, r)[0])
        # a tan core needs its own test: the colors over tan, brown among them
        ok, why = multicolor.is_proven(BASE_FILAMENT, "2", ctx, r, {DEPTH: "2"})
        self.assertFalse(ok)
        self.assertIn("filament 2", why)

    def test_one_color_missing_is_not_proven(self):
        r = [x for x in self.records() if x["surface"] != BLACK]
        self.assertFalse(multicolor.is_proven(DEPTH, "2", owl_ctx(), r)[0])


class ProvenPerObject(unittest.TestCase):
    """Each color over the core it is painted on: a plate of objects with different cores."""

    def ctx(self, **over):
        # object A: white core (1) painted tan (2); object B: black core (3) painted tan (2)
        return owl_ctx(**{**dict(objects=["2", "4"], base=None, bases=[1, 3], painted=[1, 2, 3], pairs=[[2, 1], [2, 3]],
                                 surfaces=[2], used=[1, 2, 3], unpainted_mm2=10.0), **over})

    def depth(self, surface, base, value=1.0, verdict="good"):
        return {"kind": "color_depth", "printer": P, "surface": surface, "base": base, "value": value, "verdict": verdict}

    def test_a_test_over_one_core_says_nothing_about_another(self):
        ok, why = multicolor.is_proven(DEPTH, "1", self.ctx(), [self.depth(TAN, WHITE)])
        self.assertFalse(ok)                                   # tan over black was never printed
        self.assertEqual(why, "needs a test print at 1 mm of filament 2 over filament 3")
        both = [self.depth(TAN, WHITE), self.depth(TAN, BLACK)]
        self.assertEqual(multicolor.is_proven(DEPTH, "1", self.ctx(), both), (True, ""))

    def test_prime_volume_needs_the_cores_too(self):
        # both objects painted all over with tan: the paint lists only tan, the cores still print
        ctx = self.ctx(painted=[2])
        tan_only = [{"kind": "prime_volume", "printer": P, "surface": TAN, "base": None, "value": 20.0, "verdict": "good"}]
        self.assertFalse(multicolor.is_proven("prime_volume", "20", ctx, tan_only)[0])
        every = tan_only + [dict(tan_only[0], surface=s) for s in (WHITE, BLACK)]
        self.assertTrue(multicolor.is_proven("prime_volume", "20", ctx, every)[0])

    def test_from_the_paint_of_a_project(self):
        with tempfile.TemporaryDirectory() as d:
            project = Project(make_project(Path(d) / "u1.3mf", dict(U1_SETTINGS)))   # plate 2: objects 6 and 7, both filament 1
            rows = [{"object": "6", "base": 1, "painted": [2], "unpainted_mm2": 5.0},
                    {"object": "7", "base": 3, "painted": [2, 1], "unpainted_mm2": 0.0}]   # a part of 7 prints in filament 3
            paint = {"by_filament": [{"slot": 1}, {"slot": 2}, {"slot": 3}], "by_object": rows}
            ctx = multicolor.context(project, 2, paint, None)
            none = multicolor.context(project, 2, {"by_filament": [{"slot": 1}, {"slot": 2}, {"slot": 3}]}, None)
        self.assertEqual(ctx["pairs"], [[1, 3], [2, 1], [2, 3]])
        self.assertEqual((ctx["surfaces"], ctx["used"]), ([1, 2], [1, 2, 3]))
        self.assertEqual(none["pairs"], [[2, 1], [3, 1]])      # no rows per object: every color over the one core

    def test_a_painted_filament_the_project_lacks_is_never_proven_and_never_a_crash(self):
        ctx = owl_ctx(painted=[1, 2, 3, 4, 9], pairs=[[1, 4], [9, 4]], used=[1, 4, 9], missing=[9])
        r = [{"kind": "color_depth", "printer": P, "surface": WHITE, "base": BROWN, "value": 1.0, "verdict": "good"}]
        ok, why = multicolor.is_proven(DEPTH, "1", ctx, r)
        self.assertFalse(ok)
        self.assertIn("filament 9", why)
        self.assertFalse(multicolor.is_proven("prime_volume", "20", ctx, [])[0])
        self.assertFalse(multicolor.is_proven(BASE_FILAMENT, "9", ctx, r, {DEPTH: "2"})[0])


def effect(key, value, saving, proven=True, helps=True, with_=None, run=None):
    return {"key": key, "value": value, "saving": saving, "proven": proven, "helps": helps, "measured": True,
            "with": with_ or {}, "run_id": run or f"{key}-{value}",
            "changes": [{"key": key, "value": value, "object_id": None}]}


class Choose(unittest.TestCase):
    # the owl's measured savings (time + weight, relative): depth 1 > 2 > 3, prime 15 > 20 > 30
    EFFECTS = [effect(DEPTH, "1", 0.55, proven=False), effect(DEPTH, "2", 0.44), effect(DEPTH, "3", 0.35),
               effect("prime_volume", "30", 0.10), effect("prime_volume", "20", 0.20, proven=False),
               effect("prime_volume", "15", 0.26, proven=False)]

    def test_best_of_each(self):
        best = multicolor.choose(self.EFFECTS, proven_only=False)
        self.assertEqual({k: e["value"] for k, e in best.items()}, {DEPTH: "1", "prime_volume": "15"})

    def test_only_what_tests_allow(self):
        best = multicolor.choose(self.EFFECTS, proven_only=True)
        self.assertEqual({k: e["value"] for k, e in best.items()}, {DEPTH: "2", "prime_volume": "30"})

    def test_nothing_proven_nothing_recommended(self):
        best = multicolor.choose([dict(e, proven=False) for e in self.EFFECTS], proven_only=True)
        self.assertEqual(best, {})

    def test_changes_that_dont_help_are_left_out(self):
        best = multicolor.choose([effect(DEPTH, "2", 0.4, helps=False)], proven_only=False)
        self.assertEqual(best, {})

    def test_core_only_with_its_depth_and_only_if_it_adds(self):
        core = effect(BASE_FILAMENT, "2", 0.50, with_={DEPTH: "2"})
        # depth 1 wins: the core was measured at 2 mm, so it can't join
        best = multicolor.choose(self.EFFECTS + [core], proven_only=False)
        self.assertNotIn(BASE_FILAMENT, best)
        # depth 2 wins and the core saves more than depth 2 alone: it joins
        best = multicolor.choose(self.EFFECTS + [core], proven_only=True)
        self.assertEqual(best[BASE_FILAMENT]["value"], "2")
        # a core that saves less than depth 2 alone (the owl's white core: 321.57 g vs 307 g) stays out
        worse = effect(BASE_FILAMENT, "1", 0.30, with_={DEPTH: "2"})
        self.assertNotIn(BASE_FILAMENT, multicolor.choose(self.EFFECTS + [worse], proven_only=True))

    def test_a_core_in_play_goes_by_its_own_proof(self):
        # the colors were tested over tan at 2 mm, never over the current brown: with tan as the
        # core, brown is no longer under them, so nothing about brown has to be shown
        depth2 = effect(DEPTH, "2", 0.30, proven=False)
        core = effect(BASE_FILAMENT, "2", 0.45, proven=True, with_={DEPTH: "2"})
        best = multicolor.choose([depth2, core], proven_only=True)
        self.assertEqual({k: e["value"] for k, e in best.items()}, {DEPTH: "2", BASE_FILAMENT: "2"})
        # the other side: the core itself not shown to look right
        self.assertEqual(multicolor.choose([depth2, dict(core, proven=False)], proven_only=True), {})
        # and a depth that was never measured alone gives nothing to compare the core with
        self.assertEqual(multicolor.choose([core], proven_only=True), {})

    def test_the_files_own_depth_is_a_probe_depth_with_nothing_to_choose(self):
        # the file limits the depth to 2 mm already: no candidate for 2 mm, the core and interlocking
        # are measured against the current settings themselves
        now = {DEPTH: "2"}
        core = effect(BASE_FILAMENT, "2", 0.20, with_={DEPTH: "2"})
        inter = effect(INTER, "1", 0.05, with_={DEPTH: "2"})
        self.assertEqual(set(multicolor.choose([core], False, now)), {BASE_FILAMENT})
        self.assertEqual(set(multicolor.choose([inter], False, now)), {INTER})
        self.assertEqual(multicolor.choose([core, inter], False, {DEPTH: "0"}), {})   # the other side: 2 mm isn't the file's
        # another depth that saves more alone wins over the pair; one that saves less doesn't
        self.assertEqual(set(multicolor.choose([core, effect(DEPTH, "1", 0.30)], False, now)), {DEPTH})
        self.assertEqual(set(multicolor.choose([core, effect(DEPTH, "1", 0.10)], False, now)), {BASE_FILAMENT})
        cands, _ = multicolor.candidates(owl_ctx(current={**owl_ctx()["current"], DEPTH: "2"}))
        core_c = next(c for c in cands if c["key"] == BASE_FILAMENT)
        self.assertEqual([c["key"] for c in core_c["changes"]], [BASE_FILAMENT])     # the depth is there already

    def test_interlocking_has_to_beat_its_depth_alone(self):
        depths = [effect(DEPTH, "1", 0.20), effect(DEPTH, "2", 0.30), effect(DEPTH, "3", 0.10)]
        worse = effect(INTER, "1", 0.25, with_={DEPTH: "2"})    # better than now, but that's the depth's doing
        self.assertEqual(set(multicolor.choose(depths + [worse], True)), {DEPTH})
        better = effect(INTER, "1", 0.33, with_={DEPTH: "2"})
        self.assertEqual(set(multicolor.choose(depths + [better], True)), {DEPTH, INTER})
        # only with the depth it was measured with
        self.assertEqual(set(multicolor.choose([effect(DEPTH, "1", 0.50)] + depths[1:] + [better], True)), {DEPTH})
        # next to a new core its test (over the current core) doesn't count
        core = effect(BASE_FILAMENT, "2", 0.40, with_={DEPTH: "2"})
        self.assertEqual(set(multicolor.choose(depths + [better, core], True)), {DEPTH, BASE_FILAMENT})
        self.assertEqual(set(multicolor.choose(depths + [better, core], False)), {DEPTH, BASE_FILAMENT, INTER})

    def test_combined_changes_keep_one_per_setting_and_object(self):
        best = multicolor.choose(self.EFFECTS + [effect(BASE_FILAMENT, "2", 0.5, with_={DEPTH: "2"})], proven_only=True)
        best[BASE_FILAMENT]["changes"] = [{"key": DEPTH, "value": "2", "object_id": None},
                                          {"key": BASE_FILAMENT, "value": "2", "object_id": "2"}]
        changes = multicolor.combined_changes(best)
        self.assertEqual(sorted((c["key"], c["object_id"]) for c in changes),
                         sorted([(DEPTH, None), ("prime_volume", None), (BASE_FILAMENT, "2")]))

    def test_saving_and_thresholds(self):
        base = {"total_s": 1000.0, "grams": 100.0, "tolerance_s": 0.5}
        self.assertAlmostEqual(multicolor.saving({"total_s": 900.0, "grams": 90.0}, base), 0.2)
        self.assertEqual(multicolor.thresholds(base), {"time_s": 2.0, "grams": 0.1})


class TheOwl(unittest.TestCase):
    """The numbers that have to keep holding: one object, core 4, colors 1 to 3."""
    SAVINGS = [(DEPTH, "1", 0.55, {}), (DEPTH, "2", 0.44, {}), (DEPTH, "3", 0.35, {}), ("prime_volume", "30", 0.10, {}),
               ("prime_volume", "20", 0.20, {}), ("prime_volume", "15", 0.26, {}),
               (BASE_FILAMENT, "2", 0.40, {DEPTH: "2"})]      # tan as the core: less than 2 mm alone

    def chosen(self, records, proven_only=True):
        ctx = owl_ctx()
        effects = [effect(k, v, saving, multicolor.is_proven(k, v, ctx, records, w)[0], with_=w) for k, v, saving, w in self.SAVINGS]
        return {k: e["value"] for k, e in multicolor.choose(effects, proven_only, ctx["current"]).items()}

    def test_nothing_recorded_nothing_recommended(self):
        self.assertEqual(self.chosen([]), {})
        self.assertEqual(self.chosen([], proven_only=False), {DEPTH: "1", "prime_volume": "15"})

    def test_depth_2_and_prime_15_recorded(self):
        r = [{"kind": "color_depth", "printer": P, "surface": s, "base": BROWN, "value": 2.0, "verdict": "good"} for s in (WHITE, TAN, BLACK)]
        r += [{"kind": "prime_volume", "printer": P, "surface": s, "base": None, "value": 15.0, "verdict": "good"} for s in (WHITE, TAN, BLACK, BROWN)]
        self.assertEqual(self.chosen(r), {DEPTH: "2", "prime_volume": "15"})
        # tan as the core stays out even when the colors over tan were tested: it saves less than 2 mm alone
        r += [{"kind": "color_depth", "printer": P, "surface": s, "base": TAN, "value": 2.0, "verdict": "good"} for s in (WHITE, BLACK, BROWN)]
        self.assertEqual(self.chosen(r), {DEPTH: "2", "prime_volume": "15"})


class Context(unittest.TestCase):
    def test_values_from_the_file_are_numbers_or_the_slicers_words(self):
        settings = dict(U1_SETTINGS, prime_volume='<img src=x onerror=alert(1)>', wipe_tower_wall_type="rib",
                        enable_prime_tower="1", mmu_segmented_region_max_width="0.5")
        with tempfile.TemporaryDirectory() as d:
            project = Project(make_project(Path(d) / "u1.3mf", settings))
            project.used = project.print_settings.get            # the file's own values, as when it lists them as changes
            ctx = multicolor.context(project, 1, None, None)
        self.assertIsNone(ctx["current"]["prime_volume"])       # markup doesn't travel to the page
        self.assertEqual((ctx["current"]["wipe_tower_wall_type"], ctx["current"]["enable_prime_tower"], ctx["current"][DEPTH]),
                         ("rib", "1", "0.5"))
        json.dumps(ctx)

    def test_print_wide_values_are_the_ones_the_slicer_slices_with(self):
        with tempfile.TemporaryDirectory() as d:
            project = Project(make_project(Path(d) / "u1.3mf", dict(U1_SETTINGS)))
            project.used = lambda key: {"prime_volume": "30", "filament_minimal_purge_on_wipe_tower": ["20"] * 4}.get(
                key, project.print_settings.get(key))            # a re-base that changes them
            ctx = multicolor.context(project, 1, {"by_filament": [{"slot": 1}, {"slot": 2}]}, None)
        self.assertEqual((ctx["current"]["prime_volume"], ctx["purge_floor"]), ("30", 20.0))

    def test_from_a_project(self):
        settings = dict(U1_SETTINGS)
        with tempfile.TemporaryDirectory() as d:
            project = Project(make_project(Path(d) / "u1.3mf", settings))
            paint = {"by_filament": [{"slot": 1}, {"slot": 2}], "unpainted_mm2": 0.0, "base_candidates": [1, 2]}
            ctx = multicolor.context(project, 1, paint, {"tower_g": 3.2, "tool_changes": 40})
        self.assertEqual(ctx["base"], 1)
        self.assertEqual(ctx["surfaces"], [2])
        self.assertEqual(ctx["purge_floor"], 15.0)
        self.assertEqual(ctx["current"][DEPTH], "0")
        self.assertEqual(ctx["current"]["prime_volume"], "45")
        self.assertEqual(ctx["per_object"], [])
        self.assertTrue(ctx["tower"])
        self.assertEqual(ctx["filament_ids"][2], calibration.filament_id("PLA @U1", "#BF9573"))

    def test_a_test_plate_sets_its_depths_per_object(self):
        settings = dict(U1_SETTINGS, printable_area=["0x0", "270x0", "270x270", "0x270"])
        plate = testplate.make(json.dumps(settings).encode(), "Snapmaker_Orca-2.4.2", 4, [1, 2], [0, 2, 3])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "t.3mf"
            path.write_bytes(plate.data)
            project = Project(path)
            ctx = multicolor.context(project, 1, {"by_filament": [{"slot": 1}, {"slot": 2}, {"slot": 4}]}, None)
        self.assertEqual(ctx["per_object"], ["mmu_segmented_region_interlocking_depth", DEPTH])
        self.assertIsNone(ctx["current"][DEPTH])        # 0, 2 and 3: the objects differ
        self.assertEqual(ctx["current"]["mmu_segmented_region_interlocking_depth"], "0")
        self.assertEqual(ctx["base"], 4)
        self.assertFalse(ctx["tower"])                  # not sliced yet


class CoreFilamentBuild(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.path = make_project(Path(self.d.name) / "u1.3mf", dict(U1_SETTINGS))
        self.project = Project(self.path)

    def tearDown(self):
        self.d.cleanup()

    def model_settings(self, data):
        with zipfile.ZipFile(__import__("io").BytesIO(data)) as z:
            return z.read("Metadata/model_settings.config").decode()

    def test_changes_only_the_objects_own_filament(self):
        before = self.model_settings(self.project.source_bytes())
        after = self.model_settings(self.project.build([Change(BASE_FILAMENT, "3", "4")]))
        self.assertIn('<metadata key="name" value="lid.stl"/>\n    <metadata key="extruder" value="3"/>', after)
        self.assertEqual(after.replace('value="3"/>', 'value="1"/>', 1), before)

    def test_refuses_a_filament_the_project_lacks(self):
        for bad in ("5", "0", "x", None):
            with self.assertRaises(ProjectError):
                self.project.build([Change(BASE_FILAMENT, bad, "4")])

    def test_refuses_parts_with_filaments_of_their_own(self):
        xml = self.model_settings(self.project.source_bytes()).replace(
            '<metadata key="small_perimeter_speed" value="80%,nil,nil"/>',
            '<metadata key="small_perimeter_speed" value="80%,nil,nil"/>\n      <metadata key="extruder" value="2"/>')
        src = self.project.source_bytes()
        out = __import__("io").BytesIO()
        with zipfile.ZipFile(__import__("io").BytesIO(src)) as zin, zipfile.ZipFile(out, "w") as zout:
            for item in zin.infolist():
                data = xml.encode() if item.filename == "Metadata/model_settings.config" else zin.read(item)
                zout.writestr(item, data)
        project = Project(self.path, data=out.getvalue())
        with self.assertRaises(ProjectError):
            project.build([Change(BASE_FILAMENT, "2", "4")])


if __name__ == "__main__":
    unittest.main()


class Routes(unittest.TestCase):
    """The Colors tab's API on a real project (a generated test plate), without slicing."""

    def setUp(self):
        import importlib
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
        settings = dict(U1_SETTINGS, printable_area=["0x0", "270x0", "270x270", "0x270"])
        self.file = root / "column.3mf"
        self.file.write_bytes(testplate.make(json.dumps(settings).encode(), "Snapmaker_Orca-2.4.2", 4, [1, 2], [0]).data)
        self.hub = self.server.Hub(start_worker=False)
        self.app = self.hub.open(str(self.file))
        import time
        t0 = time.time()
        while self.app.paint.get(1)["status"] == "reading" and time.time() - t0 < 10:
            time.sleep(0.02)

    def tearDown(self):
        import importlib
        self.cache.stop()
        self.env.stop()
        importlib.reload(self.server)
        self.tmp.cleanup()

    def call(self, method, route, body=None, qs=None):
        out = {}

        class H:
            hub = self.hub

            def _json(self, obj, code=200):
                out["json"] = obj

            def _body(self):
                return body or {}

        self.app.extensions[f"{method} {route[0]}"](H(), route, qs or {})
        return out["json"]

    def test_record_read_and_remove_a_test_result(self):
        rec = self.call("POST", ["calibration"], {"plate": 1, "kind": "color_depth", "surface": 1, "base": 4,
                                                  "value": "2", "verdict": "good", "note": "crisp"})
        self.assertEqual(rec["surface"], calibration.filament_id("PLA @U1", "#FFFFFF"))
        self.assertEqual(rec["labels"]["base"]["colour"], "#795A4D")
        view = self.call("GET", ["calibration"], qs={"plate": "1"})
        self.assertEqual([(r["surface_slot"], r["base_slot"]) for r in view["records"]], [(1, 4)])
        self.assertEqual(view["depth_floors"], {"1": 2.0, "2": None})
        self.assertEqual(view["test_plate"]["core"], 4)
        self.assertEqual(view["test_plate"]["surfaces"], [1, 2])
        # kept for every project: a second hub on the same data folder reads it
        self.assertEqual(len(self.server.Hub(start_worker=False).calibrations.for_printer(view["printer"])), 1)
        self.call("DELETE", ["calibration", rec["id"]])
        self.assertEqual(self.call("GET", ["calibration"], qs={"plate": "1"})["records"], [])

    def test_bad_records_are_refused(self):
        for body in ({"kind": "color_depth", "surface": 9, "value": "2", "verdict": "good"},
                     {"kind": "color_depth", "surface": 1, "value": "x", "verdict": "good"},
                     {"kind": "color_depth", "surface": 1, "value": "2", "verdict": "great"}):
            with self.assertRaises(ValueError):
                self.call("POST", ["calibration"], {"plate": 1, **body})

    def test_make_and_save_a_test_plate(self):
        dest = Path(self.tmp.name) / "out" / "test"
        res = self.call("POST", ["testplate"], {"plate": 1, "depths": [0, 2], "prime_volume": "20", "path": str(dest)})
        self.assertEqual(res["saved"], str(dest) + ".3mf")
        self.assertEqual([c["depth_mm"] for c in res["plate"]["columns"]], [0, 2])
        self.assertEqual(res["plate"]["zones"], [1, 2])     # the plate's painted colors, core 4 left out
        saved = Project(Path(res["saved"]))
        self.assertEqual(saved.print_settings["prime_volume"], "20")
        with self.assertRaises(ProjectError):              # no overwriting unless asked
            self.call("POST", ["testplate"], {"plate": 1, "path": str(dest)})

    def test_a_plan_waits_for_the_current_settings(self):
        plan = self.call("POST", ["colors"], {"plate": 1, "include": []})
        self.assertEqual(plan["stage"], "baseline")
        data = self.call("GET", ["colors"], qs={"plate": "1"})
        self.assertEqual(data["plan"]["id"], plan["id"])
        self.assertIsNone(data["preview"])
        self.assertEqual(data["context"]["per_object"], ["mmu_segmented_region_interlocking_depth", DEPTH])
        self.call("POST", ["colors", plan["id"], "stop"])
        self.assertTrue(self.app.colorplans.items[plan["id"]]["stopped"])
        self.call("DELETE", ["colors", plan["id"]])
        self.assertIsNone(self.call("GET", ["colors"], qs={"plate": "1"})["plan"])


class TestPlateDefaults(unittest.TestCase):
    """The test plate form starts on the core the painted colors sit on."""

    def ctx(self, base, pairs, surfaces):
        return {"base": base, "pairs": [list(p) for p in pairs], "surfaces": surfaces, "painted": sorted({s for s, _ in pairs})}

    def test_one_core(self):
        d = multicolor._test_plate_defaults(self.ctx(4, [(1, 4), (2, 4), (3, 4)], [1, 2, 3]))
        self.assertEqual((d["core"], d["surfaces"]), (4, [1, 2, 3]))

    def test_objects_with_their_own_cores_pick_the_painted_one(self):
        # a body made of colored parts on filament 1 and a head painted white, red and brown over beige (3)
        d = multicolor._test_plate_defaults(self.ctx(None, [(1, 3), (2, 3), (4, 3)], [1, 2, 4]))
        self.assertEqual((d["core"], d["surfaces"]), (3, [1, 2, 4]))
