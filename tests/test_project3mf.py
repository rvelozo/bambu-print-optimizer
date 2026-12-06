import io
import json
import tempfile
import unicodedata
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest import mock

from slicer_optimizer.project3mf import MODEL_SETTINGS, PROJECT_SETTINGS, Change, Project, ProjectError

from .fixtures import make_project


def entries(data_or_path):
    src = io.BytesIO(data_or_path) if isinstance(data_or_path, bytes) else data_or_path
    with zipfile.ZipFile(src) as z:
        return {i.filename: (i.CRC, i.compress_type, i.date_time, z.read(i.filename)) for i in z.infolist()}


class StubPresets:
    """Stands in for the app's system presets so the tests don't need Bambu Studio."""

    process = {"bridge_speed": ["50", "50", "50"], "top_shell_layers": "5", "enable_arc_fitting": "1",
               "sparse_infill_density": "15%", "enable_support": "0"}

    def group(self, key):
        return "process" if key in self.process else ("filament" if key.startswith("filament_") else None)

    filaments = [{"filament_max_volumetric_speed": "16"}, {"filament_max_volumetric_speed": "12"}]

    def process_default(self, key):
        return self.process.get(key)

    def filament_default(self, slot, key):
        return self.filaments[slot].get(key) if slot < len(self.filaments) else None


class ProjectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = make_project(Path(self.tmp.name) / "p.3mf")
        self.pr = Project(self.path, presets=StubPresets())

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_objects_plates_and_overrides(self):
        self.assertEqual([o.id for o in self.pr.objects], ["6", "4", "7"])
        self.assertEqual([p.index for p in self.pr.plates], [1, 2])
        self.assertEqual([o.id for o in self.pr.objects_on_plate(2)], ["6", "7"])
        lid = self.pr.object("4")
        self.assertEqual(lid.overrides, {"sparse_infill_density": "12%"})
        self.assertEqual(lid.parts[0].overrides, {"small_perimeter_speed": "80%,nil,nil"})
        self.assertEqual([o.id for o in self.pr.find_objects("rail.stl")], ["6", "7"])
        self.assertEqual(self.pr.plate_of("7"), 2)
        self.assertEqual(self.pr.modified_vs_system(), {"process": ["enable_arc_fitting"]})

    def test_effective_value_and_source(self):
        lid = self.pr.object("4")
        self.assertEqual(self.pr.effective("sparse_infill_density", lid), ("12%", "object"))
        self.assertEqual(self.pr.effective("top_shell_layers", lid), ("5", "print-wide"))
        self.assertEqual(self.pr.effective("small_perimeter_speed", lid), ("80%,nil,nil", "part"))

    def test_no_changes_keeps_every_entry_identical(self):
        before, after = entries(self.path), entries(self.pr.build([]))
        self.assertEqual(before, after)

    def test_object_override_insert_is_alphabetical_and_isolated(self):
        data = self.pr.build([Change("bridge_speed", "100", "4"), Change("top_shell_layers", "3", "4")])
        before, after = entries(self.path), entries(data)
        for name in before:
            if name != MODEL_SETTINGS:
                self.assertEqual(before[name], after[name], name)
        xml = after[MODEL_SETTINGS][3].decode()
        lid_block = xml.split('<object id="4">')[1].split("<part")[0]
        keys = [line.split('key="')[1].split('"')[0] for line in lid_block.splitlines() if 'key="' in line]
        self.assertEqual(keys, ["name", "bridge_speed", "extruder", "sparse_infill_density", "top_shell_layers"])
        rail_block = xml.split('<object id="6">')[1].split("</object>")[0]
        self.assertNotIn("bridge_speed", rail_block)
        p2 = Project(self._write(data))
        self.assertEqual(p2.object("4").overrides["bridge_speed"], "100")
        self.assertEqual(p2.object("4").parts[0].overrides, {"small_perimeter_speed": "80%,nil,nil"})

    def test_replace_and_remove_override(self):
        p2 = Project(self._write(self.pr.build([Change("sparse_infill_density", "10%", "4")])))
        self.assertEqual(p2.object("4").overrides["sparse_infill_density"], "10%")
        p3 = Project(self._write(p2.build([Change("sparse_infill_density", None, "4")])))
        self.assertNotIn("sparse_infill_density", p3.object("4").overrides)
        # removing an override that isn't there changes nothing
        self.assertEqual(entries(p3.build([Change("sparse_infill_density", None, "4")])), entries(p3.path))

    def test_value_is_escaped(self):
        p2 = Project(self._write(self.pr.build([Change("sparse_infill_density", 'a"<&>', "4")])))
        self.assertEqual(p2.object("4").overrides["sparse_infill_density"], 'a"<&>')

    def test_print_wide_scalar_and_list(self):
        data = self.pr.build([Change("top_shell_layers", "3"), Change("bridge_speed", "100")])
        cfg = json.loads(entries(data)[PROJECT_SETTINGS][3])
        self.assertEqual(cfg["top_shell_layers"], "3")
        self.assertEqual(cfg["bridge_speed"], ["100", "100", "100"])
        self.assertEqual(cfg["different_settings_to_system"][0], "bridge_speed;enable_arc_fitting;top_shell_layers")
        self.assertEqual(self.pr.notes, [])
        untouched = {k: v for k, v in cfg.items() if k not in ("top_shell_layers", "bridge_speed", "different_settings_to_system")}
        orig = {k: v for k, v in self.pr.print_settings.items() if k in untouched}
        self.assertEqual(untouched, orig)
        self.assertEqual(entries(data)[MODEL_SETTINGS], entries(self.path)[MODEL_SETTINGS])

    def test_change_record_follows_system_defaults(self):
        changed = Project(self._write(self.pr.build([Change("top_shell_layers", "3")])), presets=StubPresets())
        back = json.loads(entries(changed.build([Change("top_shell_layers", "5")]))[PROJECT_SETTINGS][3])
        self.assertEqual(back["different_settings_to_system"][0], "enable_arc_fitting")
        # filament settings: one record per filament slot, each against its own system preset
        raised = json.loads(entries(self.pr.build([Change("filament_max_volumetric_speed", "20")]))[PROJECT_SETTINGS][3])
        self.assertEqual(raised["different_settings_to_system"][1:3], ["filament_max_volumetric_speed"] * 2)
        self.assertEqual(self.pr.notes, [])
        one = json.loads(entries(self.pr.build([Change("filament_max_volumetric_speed", ("16", "20"))]))[PROJECT_SETTINGS][3])
        self.assertEqual(one["different_settings_to_system"][1:3], ["", "filament_max_volumetric_speed"])
        self.assertTrue(self.pr.is_system_default("top_shell_layers", "5"))
        self.assertFalse(self.pr.is_system_default("top_shell_layers", "3"))
        self.assertIsNone(self.pr.is_system_default("filament_max_volumetric_speed", "16"))

    def test_build_is_deterministic(self):
        ch = [Change("bridge_speed", "100", "4"), Change("top_shell_layers", "3")]
        self.assertEqual(self.pr.build(ch), self.pr.build(ch))

    def test_refuses_bad_requests(self):
        with self.assertRaises(ProjectError):
            self.pr.build([Change("bridge_speed", "100", "99")])
        with self.assertRaises(ProjectError):
            self.pr.build([Change("name", "x", "4")])
        with self.assertRaises(ProjectError):
            self.pr.build([Change("no_such_key", "1")])
        with self.assertRaises(ProjectError):
            self.pr.save(self.path, [Change("bridge_speed", "100", "4")])
        other = Path(self.tmp.name) / "other.3mf"
        other.write_bytes(b"x")
        with self.assertRaises(ProjectError):
            self.pr.save(other, [])
        self.pr.save(other, [], overwrite=True)
        self.assertEqual(entries(other), entries(self.path))

    def _write(self, data: bytes) -> Path:
        p = Path(self.tmp.name) / f"v{len(list(Path(self.tmp.name).iterdir()))}.3mf"
        p.write_bytes(data)
        return p


class OneLineModelSettingsTest(unittest.TestCase):
    """model_settings.config written on one line, as some generators do (custom-...-ge-circle-15cm.3mf)."""

    XML = ('<?xml version="1.0" encoding="UTF-8"?>\n<config><object id="10"><metadata key="name" value="Terrain"/>'
           '<part id="2" subtype="normal_part"><metadata key="name" value="Terrain"/><metadata key="extruder" value="1"/></part>'
           '</object><object id="8"><metadata key="name" value="Trail lines"/><metadata key="extruder" value="4"/></object>'
           '<plate><metadata key="plater_id" value="1"/><model_instance><metadata key="object_id" value="10"/></model_instance>'
           '<model_instance><metadata key="object_id" value="8"/></model_instance></plate></config>')

    def test_insert_replace_remove_on_one_line(self):
        from slicer_optimizer.project3mf import _parse_model, _set_object_setting
        x = _set_object_setting(self.XML, "8", "outer_wall_speed", "60")
        self.assertIn('<metadata key="extruder" value="4"/><metadata key="outer_wall_speed" value="60"/></object>', x)
        x = _set_object_setting(x, "8", "bridge_speed", "100")  # alphabetical: before extruder
        self.assertIn('value="Trail lines"/><metadata key="bridge_speed" value="100"/><metadata key="extruder"', x)
        x = _set_object_setting(x, "10", "outer_wall_speed", "70")  # object metadata, not the part's
        self.assertIn('value="Terrain"/><metadata key="outer_wall_speed" value="70"/><part id="2"', x)
        x = _set_object_setting(x, "8", "outer_wall_speed", "65")
        x = _set_object_setting(x, "8", "bridge_speed", None)
        objs = {o.id: o for o in _parse_model(x)[0]}
        self.assertEqual(objs["8"].overrides, {"outer_wall_speed": "65"})
        self.assertEqual(objs["10"].overrides, {"outer_wall_speed": "70"})
        self.assertEqual(objs["10"].parts[0].overrides, {})
        self.assertNotIn("\n<metadata", x)  # still one line


class SnapmakerProjectTest(unittest.TestCase):
    """A U1 project: its per-variant lists, and print-wide changes the re-base would undo."""

    class Presets:
        from slicer_optimizer import slicers as _slicers
        slicer = _slicers.SNAPMAKER
        found = True
        process = {"prime_volume": "45", "sparse_infill_density": "15%", "outer_wall_speed": "200"}
        printer = {"nozzle_diameter": ["0.4"], "machine_tool_change_time": "5"}
        filaments = [{"filament_minimal_purge_on_wipe_tower": ["15"]}] * 4

        def group(self, key):
            if key in self.process:
                return "process"
            if key in self.printer:
                return "printer"
            return "filament" if key.startswith("filament_") else None

        def process_default(self, key):
            return self.process.get(key)

        def filament_default(self, slot, key):
            return self.filaments[slot].get(key)

    def setUp(self):
        from .fixtures import U1_SETTINGS
        self.tmp = tempfile.TemporaryDirectory()
        self.pr = Project(make_project(Path(self.tmp.name) / "u1.3mf", U1_SETTINGS), presets=self.Presets())

    def tearDown(self):
        self.tmp.cleanup()

    def test_variant_lists(self):
        self.assertEqual(self.pr.variants(), ["standard", "high_flow"])
        self.assertEqual(self.pr.active(self.pr.print_settings["outer_wall_speed"]), "200")

    def test_print_wide_changes_are_recorded_or_refused(self):
        changed = Project(self._write(self.pr.build([Change("prime_volume", "15")])), presets=self.Presets())
        self.assertEqual(changed.print_settings["prime_volume"], "15")
        self.assertIn("prime_volume", changed.print_settings["different_settings_to_system"][0].split(";"))
        # back to the preset's value: no longer listed, and the re-base gives that value anyway
        back = Project(self._write(changed.build([Change("prime_volume", "45")])), presets=self.Presets())
        self.assertNotIn("prime_volume", back.print_settings["different_settings_to_system"][0].split(";"))
        # a printer setting can't be recorded here: the re-base would put the preset's value back
        with self.assertRaises(ProjectError):
            self.pr.build([Change("nozzle_diameter", ("0.6",))])

    def _write(self, data: bytes) -> Path:
        p = Path(self.tmp.name) / "variant.3mf"
        p.write_bytes(data)
        return p



def project_bytes(model: str | bytes | None = None, settings: dict | bytes | None = None, extra=()) -> bytes:
    from .fixtures import MODEL_SETTINGS as MODEL, PRINT_SETTINGS
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/3dmodel.model", b"<model>" + bytes(range(256)) * 40 + b"</model>")
        raw = settings if isinstance(settings, bytes) else (json.dumps(settings or PRINT_SETTINGS, indent=4) + "\n").encode()
        z.writestr(PROJECT_SETTINGS, raw)
        z.writestr(MODEL_SETTINGS, model if isinstance(model, bytes) else (model or MODEL).encode())
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")      # zipfile warns about a second entry of one name
            for name, data in extra:
                z.writestr(name, data)
    return buf.getvalue()


def load(data: bytes) -> Project:
    return Project("crafted.3mf", presets=StubPresets(), data=data)


class TheSourceIsNeverWritten(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def spellings(self):
        """(name on disk, another spelling of it) for each way this volume takes two names for one file."""
        out = []
        for on_disk, other in (("Lid.3mf", "lid.3mf"), (unicodedata.normalize("NFD", "pe\u00e7a.3mf"),
                                                        unicodedata.normalize("NFC", "pe\u00e7a.3mf"))):
            sub = self.dir / str(len(out))
            sub.mkdir()
            make_project(sub / on_disk)
            if (sub / other).exists():
                out.append((sub / on_disk, sub / other))
        return out

    def test_another_spelling_of_its_name_is_still_the_source(self):
        from slicer_optimizer import slicing, trial
        pairs = self.spellings()
        if not pairs:
            self.skipTest("this volume tells every spelling apart")
        for source, other in pairs:
            before = source.read_bytes()
            pr = Project(source, presets=StubPresets())
            ch = [Change("bridge_speed", "100", "4")]
            with self.assertRaises(ProjectError):
                pr.save(other, ch, overwrite=True)
            res = slicing.SliceResult(1, 100.0, 90.0, 10.0, {}, [], "s", 1.0)
            with self.assertRaises(ProjectError):
                trial.save_variant(pr, trial.Trial(1, [], res, res, pr.build(ch)), other, overwrite=True)
            self.assertEqual(source.read_bytes(), before)
            self.assertEqual(len(list(source.parent.iterdir())), 1)       # no provenance, no temp file

    def test_built_from_the_bytes_first_read(self):
        path = make_project(self.dir / "p.3mf")
        pr = Project(path)                       # as the command line opens it
        before = path.read_bytes()
        with zipfile.ZipFile(path) as z:
            items = [(i, z.read(i.filename)) for i in z.infolist()]
        with zipfile.ZipFile(path, "w") as z:    # the slicer saves the project again while a trial runs
            for info, data in items:
                z.writestr(info, b"<model>new</model>" if info.filename == "3D/3dmodel.model" else data.replace(b"12%", b"50%"))
        self.assertEqual(pr.source_bytes(), before)
        variant = entries(pr.build([Change("bridge_speed", "100", "4")]))
        self.assertEqual(variant["3D/3dmodel.model"], entries(before)["3D/3dmodel.model"])
        self.assertIn(b'value="12%"', variant[MODEL_SETTINGS][3])

    def test_saving_leaves_no_temp_file_and_takes_none(self):
        path = make_project(self.dir / "p.3mf")
        mine = self.dir / "v.3mf.tmp"            # somebody's file, where the temp file used to go
        mine.write_bytes(b"keep me")
        Project(path, presets=StubPresets()).save(self.dir / "v.3mf", [Change("bridge_speed", "100", "4")])
        self.assertEqual(mine.read_bytes(), b"keep me")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["p.3mf", "v.3mf", "v.3mf.tmp"])


class FilesFromAnywhere(unittest.TestCase):
    """A project that is damaged, or made to break things: a ProjectError that names the file, or a refusal."""

    def test_unreadable_projects(self):
        from .fixtures import MODEL_SETTINGS as MODEL, PRINT_SETTINGS
        damaged = bytearray(project_bytes())
        at = 30 + len("3D/3dmodel.model")
        damaged[at:at + 40] = b"\xff" * 40      # garbage where the model's deflate stream starts
        cases = {
            "malformed XML": project_bytes(model="<config><object id=\"1\"></config>"),
            "XML in UTF-16": project_bytes(model=MODEL.encode("utf-16")),
            "malformed JSON": project_bytes(settings=b"{not json"),
            "JSON that is a list": project_bytes(settings=b"[]"),
            "a plate numbered in words": project_bytes(model=MODEL.replace('key="plater_id" value="1"', 'key="plater_id" value="one"')),
            "a filament named in letters": project_bytes(model=MODEL.replace('key="extruder" value="1"', 'key="extruder" value="A"', 1)),
            "the settings twice": project_bytes(extra=[(PROJECT_SETTINGS, json.dumps({**PRINT_SETTINGS, "sparse_infill_density": "1%"}))]),
            "not a zip": b"PK not really",
        }
        for what, data in cases.items():
            with self.assertRaises(ProjectError, msg=what) as e:
                load(data)
            self.assertIn("crafted.3mf", str(e.exception), what)
        pr = load(bytes(damaged))                # the settings read; the model can't be copied
        self.assertIsNone(pr.application)
        with self.assertRaises(ProjectError):
            pr.build([Change("bridge_speed", "100", "4")])

    def test_an_entry_too_large_to_be_settings(self):
        from slicer_optimizer import project3mf
        with mock.patch.object(project3mf, "MAX_CONFIG_BYTES", 100):
            with self.assertRaises(ProjectError) as e:
                load(project_bytes())
        self.assertIn("too large", str(e.exception))

    def test_odd_values_do_not_break_reading(self):
        from .fixtures import MODEL_SETTINGS as MODEL, PRINT_SETTINGS
        pr = load(project_bytes(model=MODEL.replace('key="extruder" value="1"', 'key="extruder" value="9"', 1),
                                settings={**PRINT_SETTINGS, "different_settings_to_system": [1, 2, 3, 4]}))
        self.assertEqual(pr.modified_vs_system(), {})
        rail = pr.object("6")                    # filament 9 of 2
        self.assertEqual(pr.filament_value("filament_max_volumetric_speed", rail), ["16", "12"])
        self.assertEqual(pr.filament_for(rail), {"slot": 9, "name": None, "max_flow": None})

    def test_two_entries_of_one_name_keep_their_own_content(self):
        data = project_bytes(extra=[("3D/3dmodel.model", b"<model>second</model>")])
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            out = load(data).build([Change("bridge_speed", "100", "4")])
        with zipfile.ZipFile(io.BytesIO(out)) as z:
            models = [z.read(i) for i in z.infolist() if i.filename == "3D/3dmodel.model"]
        self.assertEqual([m[:14] for m in models], [b"<model>\x00\x01\x02\x03\x04\x05\x06", b"<model>second<"])

    def test_the_archive_comment_is_kept(self):
        buf = io.BytesIO(project_bytes())
        with zipfile.ZipFile(buf, "a") as z:
            z.comment = b"made by a generator"
        with zipfile.ZipFile(io.BytesIO(load(buf.getvalue()).build([Change("bridge_speed", "100", "4")]))) as z:
            self.assertEqual(z.comment, b"made by a generator")

    def test_half_a_character_in_the_settings(self):
        from .fixtures import PRINT_SETTINGS
        raw = json.dumps({**PRINT_SETTINGS, "filament_notes": "\ud83d"}).encode()      # "\\ud83d" in the file
        cfg = entries(load(project_bytes(settings=raw)).build([Change("top_shell_layers", "3")]))[PROJECT_SETTINGS][3]
        self.assertIn(b'"filament_notes": "\\ud83d"', cfg)
        self.assertEqual(json.loads(cfg)["top_shell_layers"], "3")


class EditsReadBackAsMeant(unittest.TestCase):
    """The text edits against the XML parser: a file written another way is refused, never mis-edited."""

    def refused(self, model: str, change: Change):
        with self.assertRaises(ProjectError) as e:
            load(project_bytes(model=model)).build([change])
        return str(e.exception)

    def test_other_ways_of_writing_the_same_xml(self):
        from .fixtures import MODEL_SETTINGS as MODEL
        line = '<metadata key="sparse_infill_density" value="12%"/>'
        for other in ('<metadata value="12%" key="sparse_infill_density"/>', "<metadata key='sparse_infill_density' value='12%'/>"):
            model = MODEL.replace(line, other)
            self.assertIn("can't edit safely", self.refused(model, Change("sparse_infill_density", "30%", "4")))   # it added a second one
            self.assertIn("can't edit safely", self.refused(model, Change("sparse_infill_density", None, "4")))    # it removed nothing
        twin = MODEL.replace("<config>", '<config>\n  <!-- <object id="4"><metadata key="name" value="x"/></object> -->')
        self.assertIn("can't edit safely", self.refused(twin, Change("bridge_speed", "100", "4")))               # it edited the comment
        same_id = MODEL.replace('<object id="7">', '<object id="6">')
        self.assertIn("2 objects have id 6", self.refused(same_id, Change("bridge_speed", "100", "6")))

    def test_values_keep_their_tabs_and_line_breaks(self):
        for value in ("line1\nline2", "tab\there", "cr\rhere", 'a"b<c>&d', "caf\u00e9 \U0001F600"):
            pr = load(load(project_bytes()).build([Change("bridge_speed", value, "4")]))
            self.assertEqual(pr.object("4").overrides["bridge_speed"], value)

    def test_a_key_is_a_name(self):
        for key in ('x" value="1"/><metadata key="extruder', "bridge speed", ""):
            with self.assertRaises(ProjectError, msg=key):
                load(project_bytes()).build([Change(key, "2", "4")])
        with self.assertRaises(ProjectError):
            load(project_bytes()).build([Change("bridge_speed", ("1", "2", "3"), "4")])


class OnePerSlotOrOnePerVariant(unittest.TestCase):
    def test_a_filament_list_as_long_as_the_variants(self):
        from .fixtures import U1_SETTINGS
        two = {**U1_SETTINGS, **{k: U1_SETTINGS[k][:2] for k in ("filament_colour", "filament_max_volumetric_speed",
                                                                 "filament_settings_id", "nozzle_volume_type")},
               "filament_minimal_purge_on_wipe_tower": ["15", "30"], "inherits_group": [""] * 4,
               "different_settings_to_system": [""] * 4}
        pr = Project("u1.3mf", presets=SnapmakerProjectTest.Presets(), data=project_bytes(settings=two))
        with mock.patch.object(Project, "used", lambda self, key: self.print_settings.get(key)):
            self.assertEqual(pr.variants(), ["standard", "high_flow"])
            purge = pr.print_settings["filament_minimal_purge_on_wipe_tower"]
            self.assertEqual(pr.active(purge, "filament_minimal_purge_on_wipe_tower"), ["15", "30"])   # was "15"
            self.assertEqual(pr.active(["200", "500"], "outer_wall_speed"), "200")                     # one per variant
            self.assertEqual(pr.active(["15", "15"], "filament_minimal_purge_on_wipe_tower"), "15")
            self.assertEqual(pr.active(purge), "15")       # without the key it can only go by the length, as before


if __name__ == "__main__":
    unittest.main()


class PauseNotes(unittest.TestCase):
    """The pauses in the slicer's layer ruler, with the note typed for them."""

    def project_with(self, xml: bytes | None):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = make_project(Path(d.name) / "p.3mf")
        if xml is not None:
            with zipfile.ZipFile(path, "a") as z:
                z.writestr("Metadata/custom_gcode_per_layer.xml", xml)
        return Project(path)

    def test_a_pause_and_its_note(self):
        p = self.project_with(b'<?xml version="1.0"?><custom_gcodes_per_layer><plate><plate_info id="1" />'
                              b'<layer top_z="39.13" type="1" extruder="1" color="" extra="H2: red to pink | H4: green to brown" gcode="M600" />'
                              b'<mode value="MultiExtruder" /></plate></custom_gcodes_per_layer>')
        self.assertEqual(p.pause_notes(1), [{"z": 39.13, "kind": "pause", "note": "H2: red to pink | H4: green to brown"}])
        self.assertEqual(p.pause_notes(2), [])

    def test_none_or_unreadable(self):
        self.assertEqual(self.project_with(None).pause_notes(1), [])
        self.assertEqual(self.project_with(b"<not xml").pause_notes(1), [])
        self.assertEqual(self.project_with(b'<c><plate><plate_info id="1"/><layer top_z="x" type="1"/></plate></c>').pause_notes(1), [])
