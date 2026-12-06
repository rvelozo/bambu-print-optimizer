"""Read and write the settings inside a Bambu Studio .3mf project.

Print-wide settings live in Metadata/project_settings.config (JSON, one key per
setting, ~600 keys). Per-object and per-part overrides live in
Metadata/model_settings.config (XML, <metadata key=... value=...> under each
<object> and <part>). Writing a variant edits only those two entries; every
other zip entry is copied with its content, name, date and compression intact.
"""

from __future__ import annotations

import copy
import io
import json
import os
import re
import uuid
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

from . import paths

PROJECT_SETTINGS = "Metadata/project_settings.config"
MODEL_SETTINGS = "Metadata/model_settings.config"
# The two settings files are text of some tens of kilobytes (a few megabytes with thousands of
# objects). A project file comes from anywhere: an entry that claims to unpack to more than this
# is refused before it is unpacked.
MAX_CONFIG_BYTES = 64 << 20
# What reading a zip entry raises when the file is damaged or made to be: a broken archive or
# deflate stream, a compression method Python lacks, an encrypted entry, a file cut short
UNREADABLE = (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError)

# Object/part metadata that describes the mesh rather than overriding a setting.
DESCRIPTIVE_KEYS = {
    "name", "extruder", "matrix", "source_file", "source_object_id", "source_volume_id",
    "source_offset_x", "source_offset_y", "source_offset_z", "source_in_inches", "source_in_meters",
}
# A pseudo-setting for the object's own filament (its "extruder" metadata), which fills the core of a
# painted object behind a limited color depth. Only Project.build applies it; the runs API refuses it.
BASE_FILAMENT = "@base_filament"
# Plate metadata that is bookkeeping, not a print setting.
PLATE_BOOKKEEPING = {
    "plater_id", "plater_name", "locked", "thumbnail_file", "thumbnail_no_light_file",
    "top_file", "pick_file", "filament_map_mode", "filament_maps", "filament_volume_maps",
}


class ProjectError(Exception):
    pass


@dataclass
class Part:
    id: str
    name: str
    overrides: dict[str, str]


@dataclass
class Obj:
    id: str
    name: str
    extruder: str | None
    overrides: dict[str, str]
    parts: list[Part] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"object {self.id} ({self.name})"


@dataclass
class Plate:
    index: int
    name: str
    object_ids: list[str]  # one entry per instance, so a repeated id means copies
    settings: dict[str, str]


@dataclass(frozen=True)
class Change:
    """Set (or with value None, remove) one setting.

    object_id None means print-wide; removing a print-wide key is not allowed.
    A print-wide value may be a list, written as is (one entry per filament slot
    and extruder variant, for example); a single value fills every entry.
    With part_id, the change removes an override from that part of the object
    (setting part overrides isn't supported).
    """

    key: str
    value: str | tuple | None
    object_id: str | None = None
    part_id: str | None = None


class Project:
    def __init__(self, path: str | os.PathLike, presets=None, data: bytes | None = None):
        """`data`: the file's bytes, when the caller has read them already. Either way the file is
        read once: the settings, every variant built and what is sliced as "current" come from
        the same bytes even if the file changes on disk (the slicer saving over it while a trial
        runs). Anything wrong with the file is a ProjectError that names it."""
        self.path = Path(path)
        self._given_presets = presets          # stand-in presets (tests): used as they are
        self._presets = None                   # (the slicer's stamp, its SystemPresets)
        self._slicer = None                    # (both slicers' stamps, the slicer)
        self._rebase = None                    # (the slicer's stamp, rebase.Rebased)
        self._application: tuple | None = None
        self._data = data if data is not None else self.path.read_bytes()
        self.notes: list[str] = []  # remarks from the last build()
        name = self.path.name
        self._print_raw, self._model_raw = _read_configs(self._data, name)
        try:
            self.print_settings: dict = json.loads(self._print_raw)
        except (ValueError, RecursionError) as e:   # bad JSON, bytes that aren't text, nesting without end
            raise ProjectError(f"{name}: {PROJECT_SETTINGS} can't be read ({_brief(e)})") from e
        if not isinstance(self.print_settings, dict):
            raise ProjectError(f"{name}: {PROJECT_SETTINGS} holds a {type(self.print_settings).__name__}, "
                               "not settings by name")
        try:
            self._model_xml = self._model_raw.decode("utf-8")
        except UnicodeDecodeError as e:
            raise ProjectError(f"{name}: {MODEL_SETTINGS} is not UTF-8 text ({_brief(e)})") from e
        try:
            self.objects, self.plates = _parse_model(self._model_xml)
        except ProjectError as e:
            raise ProjectError(f"{name}: {e}") from e

    def _source(self):
        return io.BytesIO(self._data)

    def source_bytes(self) -> bytes:
        """The project file as it was read."""
        return self._data

    # ---- reading -------------------------------------------------------------

    @property
    def studio_version(self) -> str | None:
        """The version of the slicer that saved the file."""
        return self.print_settings.get("version")

    @property
    def application(self) -> str | None:
        """The program that saved the file, as its 3D model says ("Snapmaker_Orca-2.4.0")."""
        if self._application is None:
            from . import slicers
            self._application = (slicers.application(self._data),)
        return self._application[0]

    @property
    def slicer(self):
        """The slicer this project is sliced with (slicers.BAMBU or slicers.SNAPMAKER).

        Decided again when either slicer is installed, updated or removed while the app runs:
        which one has the project's printer may have changed."""
        from . import slicers
        stamp = tuple(s.stamp() for s in slicers.ALL)
        if self._slicer is None or self._slicer[0] != stamp:
            self._slicer = (stamp, slicers.for_project(self.print_settings, self.application))
        return self._slicer[1]

    @property
    def presets(self):
        """System presets this project is based on (empty if they can't be found), as the
        installed slicer has them now."""
        if self._given_presets is not None:
            return self._given_presets
        slicer = self.slicer
        stamp = (slicer.id, slicer.stamp())
        if self._presets is None or self._presets[0] != stamp:
            from .presets import SystemPresets
            self._presets = (stamp, SystemPresets(self.print_settings, slicer))
        return self._presets[1]

    def is_system_default(self, key: str, value) -> bool | None:
        default = self.presets.process_default(key)
        return None if default is None else _as_list(value) == _as_list(default)

    def object(self, object_id: str) -> Obj:
        for o in self.objects:
            if o.id == object_id:
                return o
        raise ProjectError(f"no object with id {object_id}")

    def plate(self, index: int) -> Plate:
        for p in self.plates:
            if p.index == index:
                return p
        raise ProjectError(f"no plate {index} (plates: {', '.join(str(p.index) for p in self.plates)})")

    def objects_on_plate(self, index: int) -> list[Obj]:
        ids = list(dict.fromkeys(self.plate(index).object_ids))
        return [self.object(i) for i in ids]

    def pause_notes(self, plate: int) -> list[dict]:
        """The pauses and filament changes the slicer's layer ruler holds for a plate
        (Metadata/custom_gcode_per_layer.xml): height, kind and the note typed with it.
        Text from the file, shown as text; [] when there is none or it can't be read."""
        try:
            with zipfile.ZipFile(self._source()) as z:
                info = z.getinfo("Metadata/custom_gcode_per_layer.xml")
                if info.file_size > 1 << 20:
                    return []
                root = ET.fromstring(z.read(info))
        except (KeyError, zipfile.BadZipFile, ET.ParseError, OSError):
            return []
        kinds = {"0": "color change", "1": "pause", "2": "tool change", "3": "template", "4": "custom G-code"}
        out = []
        for p in root.iter("plate"):
            info = p.find("plate_info")
            if info is None or str(info.get("id")) != str(plate):
                continue
            for layer in p.iter("layer"):
                try:
                    z = round(float(layer.get("top_z")), 3)
                except (TypeError, ValueError):
                    continue
                out.append({"z": z, "kind": kinds.get(str(layer.get("type")), "custom G-code"),
                            "note": str(layer.get("extra") or "")[:300]})
        return out

    def plate_of(self, object_id: str) -> int | None:
        for p in self.plates:
            if object_id in p.object_ids:
                return p.index
        return None

    def find_objects(self, ref: str) -> list[Obj]:
        """Objects matching an id or a name (names can repeat, e.g. two rails)."""
        by_id = [o for o in self.objects if o.id == ref]
        return by_id or [o for o in self.objects if o.name == ref]

    def has_key(self, key: str) -> bool:
        return key in self.print_settings

    def effective(self, key: str, obj: Obj | None = None) -> tuple[str | list | None, str]:
        """Value that applies to obj (or print-wide), and where it comes from."""
        if obj is not None:
            part_vals = {p.overrides[key] for p in obj.parts if key in p.overrides}
            if part_vals:
                return (", ".join(sorted(part_vals)), "part")
            if key in obj.overrides:
                return (obj.overrides[key], "object")
        return (self.used(key), "print-wide")

    def used(self, key: str):
        """The print-wide value the slicer slices with.

        For Bambu Studio that is the file's value. A re-basing slicer (Snapmaker Orca)
        takes the installed preset's value for every setting the file doesn't list as
        its own change, so there the file's value can differ from what is sliced
        (rebase.Rebased; the file's value stands where the preset isn't installed).
        Lists can differ from the file's in length alone: compare through active()."""
        if not self.slicer.rebases:
            return self.print_settings.get(key)
        return self._rebased().value(key)

    def _rebased(self):
        from . import rebase
        slicer = self.slicer
        stamp = slicer.stamp()
        if self._rebase is None or self._rebase[0] != stamp:
            self._rebase = (stamp, rebase.Rebased(self.print_settings, slicer))
        return self._rebase[1]

    def variants(self) -> list[str]:
        """The extruder variants per-variant lists have one entry for (Bambu P2S: Standard, High Flow,
        E3D High Flow; Snapmaker U1: standard, high_flow)."""
        found = self.used("print_extruder_variant") or self.used("printer_flow_support") or self.used("process_flow_support")
        return list(found) if isinstance(found, list) else []

    def variant_index(self) -> int:
        """Which entry of a per-extruder-variant list applies."""
        variants = self.variants()
        if self.used("print_extruder_variant"):
            want = f"{(self.used('extruder_type') or ['Direct Drive'])[0]} {(self.used('nozzle_volume_type') or ['Standard'])[0]}"
        else:
            nv = self.used("nozzle_volume_type") or ["standard"]
            want = nv[0] if isinstance(nv, list) else nv
        return variants.index(want) if want in variants else 0

    def active(self, value, key: str | None = None):
        """The value that applies to this printer: one entry of a per-variant list, else the value itself.

        Give the setting's key when there is one. A filament setting's list can hold one entry
        per filament slot (every U1 project's does), and with as many filaments as extruder
        variants its length alone reads as "one per variant": ["15", "30"] for two filaments
        came out as 15 for the whole project."""
        if not isinstance(value, list):
            return value
        n = len(self.variants())
        if n > 1 and len(value) == n and not self._one_per_slot(value, key):
            return value[self.variant_index()]
        return value[0] if len(set(map(str, value))) == 1 else value

    def _one_per_slot(self, value: list, key: str | None) -> bool:
        """Whether this list is a filament setting's with one entry per filament slot."""
        slots = self.print_settings.get("filament_settings_id")
        if key is None or not isinstance(slots, list) or len(slots) < 2 or len(value) != len(slots):
            return False
        return key.startswith("filament_") or self.presets.group(key) == "filament"

    def _slot(self, obj: Obj) -> int:
        """The object's filament slot, counted from 0 (the first when it names none)."""
        return max(int(obj.extruder or "1"), 1) - 1

    def filament_value(self, key: str, obj: Obj):
        """A filament setting's value for the object's filament slot and the active variant."""
        value = self.used(key)
        names = self.print_settings.get("filament_settings_id") or []
        if not isinstance(value, list) or not names:
            return value
        slot = self._slot(obj)
        nvar = len(self.variants()) or 1
        if slot < len(names):   # a slot the project doesn't have (a damaged file) has no value of its own
            if len(value) == len(names) * nvar:
                return value[slot * nvar + self.variant_index()]
            if len(value) == len(names):
                return value[slot]
        return self.active(value)

    def filament_for(self, obj: Obj) -> dict:
        """Filament preset name and max volumetric speed for the object's extruder slot."""
        slot = self._slot(obj)
        names = self.print_settings.get("filament_settings_id") or []
        flows = self.used("filament_max_volumetric_speed")
        flows = flows if isinstance(flows, list) else []
        nvar = len(self.variants()) or 1
        idx = slot * nvar + self.variant_index() if names and len(flows) == len(names) * nvar else slot
        return {
            "slot": slot + 1,
            "name": names[slot] if slot < len(names) else None,
            "max_flow": flows[idx] if idx < len(flows) else None,
        }

    def modified_vs_system(self) -> dict[str, list[str]]:
        """Keys the project changed from the system presets, as Bambu Studio records them."""
        raw = self.print_settings.get("different_settings_to_system") or []
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            return {}   # not the list of texts the slicers write: nothing to tell
        if not raw:
            return {}
        groups = {"process": raw[0]}
        for i, s in enumerate(raw[1:-1], start=1):
            groups[f"filament {i}"] = s
        if len(raw) > 1:
            groups["printer"] = raw[-1]
        return {k: [x for x in v.split(";") if x] for k, v in groups.items() if v}

    # ---- writing -------------------------------------------------------------

    def build(self, changes: list[Change]) -> bytes:
        """The project with changes applied, as .3mf bytes. Deterministic for equal input."""
        cfg = None
        xml = self._model_xml
        edits: dict[tuple, str | None] = {}   # (object, part, key) -> the value it must end with (None: gone)
        self.notes = []
        for ch in changes:
            if ch.object_id is None:
                if ch.value is None:
                    raise ProjectError(f"cannot remove print-wide setting {ch.key}")
                if cfg is None:
                    cfg = copy.deepcopy(self.print_settings)
                _set_print_wide(cfg, ch.key, ch.value, self.presets, self.notes)
            elif ch.part_id is not None:
                if ch.value is not None:
                    raise ProjectError(f"part overrides can only be removed ({ch.key} on part {ch.part_id})")
                self.object(ch.object_id)
                xml = _remove_part_setting(xml, ch.object_id, ch.part_id, ch.key)
                edits[(ch.object_id, ch.part_id, ch.key)] = None
            elif ch.key == BASE_FILAMENT:
                self._check_base_filament(ch)
                xml = _set_object_extruder(xml, ch.object_id, str(ch.value))
                edits[(ch.object_id, None, "extruder")] = str(ch.value)
            else:
                self.object(ch.object_id)  # raises for an unknown id
                xml = _set_object_setting(xml, ch.object_id, ch.key, ch.value)
                edits[(ch.object_id, None, ch.key)] = ch.value
        if edits:
            _check_edits(self._model_xml, xml, edits)
        replaced = {}
        if cfg is not None:
            replaced[PROJECT_SETTINGS] = _settings_bytes(cfg)
        if xml != self._model_xml:
            replaced[MODEL_SETTINGS] = xml.encode("utf-8")
        buf = io.BytesIO()
        try:
            with zipfile.ZipFile(self._source()) as zin, zipfile.ZipFile(buf, "w") as zout:
                if zin.comment:
                    zout.comment = zin.comment
                for info in zin.infolist():
                    data = replaced.get(info.filename)
                    if data is None:
                        data = zin.read(info)  # this entry, not "the entry of this name": two can share one
                    zout.writestr(info, data)
        except UNREADABLE as e:
            raise ProjectError(f"{self.path.name} is damaged: {info.filename} can't be copied ({_brief(e)})") from e
        return buf.getvalue()

    def _check_base_filament(self, ch: Change) -> None:
        obj = self.object(ch.object_id)  # raises for an unknown id
        slots = len(self.print_settings.get("filament_settings_id") or [])
        if ch.value is None or not str(ch.value).isdigit() or not 1 <= int(ch.value) <= slots:
            raise ProjectError(f"the object's filament must be one of filaments 1 to {slots}, not {ch.value!r}")
        if any(re.search(r'<metadata key="extruder"', p_xml) for p_xml in _part_blocks(self._model_xml, obj.id)):
            raise ProjectError(f"{obj.name}'s parts have filaments of their own; change those in the slicer")

    def save(self, dest: str | os.PathLike, changes: list[Change], overwrite: bool = False) -> Path:
        dest = Path(dest)
        refuse_source(dest, self.path)
        if dest.exists() and not overwrite:
            raise ProjectError(f"{dest} already exists")
        return write_bytes_atomic(dest, self.build(changes))


def refuse_source(dest: Path, source: Path) -> None:
    """Never write over the project itself, under whatever name: on a volume that ignores case
    or Unicode form (macOS), Lid.3mf and lid.3mf, or two spellings of an accented name, are one
    file, and comparing the paths as text let a variant replace its own source."""
    if paths.same_file(dest, source):
        raise ProjectError("refusing to overwrite the source project; pick another file name")


def write_bytes_atomic(dest: Path, data: bytes) -> Path:
    """Write through a temporary file of this call's own beside dest, then replace dest in one step."""
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "xb") as f:
            f.write(data)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return dest


# ---- helpers -----------------------------------------------------------------


def _brief(e: Exception) -> str:
    return str(e).splitlines()[0][:200] if str(e) else type(e).__name__


def _read_configs(data: bytes, name: str) -> tuple[bytes, bytes]:
    """The two settings files of a project, or ProjectError saying what is wrong with it."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            out = []
            for entry in (PROJECT_SETTINGS, MODEL_SETTINGS):
                found = [i for i in z.infolist() if i.filename == entry]
                if not found:
                    raise ProjectError(f"{name} is not a Bambu Studio or Snapmaker Orca project "
                                       f"(no {PROJECT_SETTINGS} or {MODEL_SETTINGS})")
                if len(found) > 1:
                    # this app would read the last, a slicer maybe another: nothing measured would mean anything
                    raise ProjectError(f"{name} holds {entry} {len(found)} times; a project has one")
                if found[0].file_size > MAX_CONFIG_BYTES:
                    raise ProjectError(f"{name}: {entry} unpacks to {found[0].file_size:,} bytes, "
                                       "too large to be a settings file")
                out.append(z.read(found[0]))
            return out[0], out[1]
    except zipfile.BadZipFile as e:
        raise ProjectError(f"{name} is not a .3mf (zip) file: {e}") from e
    except UNREADABLE as e:
        raise ProjectError(f"{name} is damaged: its settings can't be unpacked ({_brief(e)})") from e


def _settings_bytes(cfg: dict) -> bytes:
    """project_settings.config as the slicers write it."""
    text = json.dumps(cfg, indent=4, ensure_ascii=False) + "\n"
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        # Half a character (a lone "\ud83d" in the file) has no UTF-8 form: back to the escape it came as
        return re.sub("[\ud800-\udfff]", lambda m: "\\u%04x" % ord(m.group()), text).encode("utf-8")


def _metadata(elem) -> dict[str, str]:
    return {m.get("key"): m.get("value", "") for m in elem.findall("metadata") if m.get("key") is not None}


def _parse_model(xml: str) -> tuple[list[Obj], list[Plate]]:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        raise ProjectError(f"{MODEL_SETTINGS} is not well-formed XML ({e})") from e
    objects = []
    for o in root.findall("object"):
        md = _metadata(o)
        parts = []
        for p in o.findall("part"):
            pmd = _metadata(p)
            parts.append(Part(p.get("id", ""), pmd.get("name", ""),
                              {k: v for k, v in pmd.items() if k not in DESCRIPTIVE_KEYS}))
        extruder = md.get("extruder")
        if extruder is not None and not re.fullmatch(r"\d{1,6}", extruder):
            raise ProjectError(f"object {o.get('id', '')} names filament {extruder!r}, which is not a number")
        objects.append(Obj(o.get("id", ""), md.get("name", ""), extruder,
                           {k: v for k, v in md.items() if k not in DESCRIPTIVE_KEYS}, parts))
    plates = []
    for pl in root.findall("plate"):
        md = _metadata(pl)
        ids = []
        for mi in pl.findall("model_instance"):
            imd = _metadata(mi)
            if "object_id" in imd:
                ids.append(imd["object_id"])
        number = md.get("plater_id", str(len(plates) + 1))
        if not re.fullmatch(r"\d{1,6}", number):
            raise ProjectError(f"a plate is numbered {number!r}, which is not a number")
        plates.append(Plate(int(number), md.get("plater_name", ""), ids,
                            {k: v for k, v in md.items() if k not in PLATE_BOOKKEEPING}))
    return objects, plates


def _shape(elem) -> tuple:
    """An element with its <metadata> children in no particular order (the slicers read them by key)."""
    meta = sorted((tuple(sorted(c.attrib.items())) for c in elem if c.tag == "metadata"))
    return (elem.tag, tuple(sorted(elem.attrib.items())), (elem.text or "").strip(), tuple(meta),
            tuple(_shape(c) for c in elem if c.tag != "metadata"))


def _check_edits(before: str, after: str, edits: dict[tuple, str | None]) -> None:
    """Make sure the edited model_settings.config reads back as the original plus exactly these edits.

    The edits are made in the text, so that everything else stays byte for byte, and they find
    their place by the form the slicers write. A file written another way (attributes in another
    order or in single quotes, a commented-out copy of an object, two objects with one id) can
    send an edit to the wrong place or nowhere; the XML parser, which reads the file as a slicer
    does, would then disagree with what was meant. Such a file is refused, never mis-edited."""
    expected = ET.fromstring(before)
    for (object_id, part_id, key), value in edits.items():
        objs = [o for o in expected.findall("object") if o.get("id") == object_id]
        if len(objs) != 1:
            raise ProjectError(f"{len(objs)} objects have id {object_id} in {MODEL_SETTINGS}: "
                               "can't tell which one to change")
        target = objs[0]
        if part_id is not None:
            parts = [p for p in target.findall("part") if p.get("id") == part_id]
            if len(parts) != 1:
                raise ProjectError(f"{len(parts)} parts have id {part_id} in object {object_id}: "
                                   "can't tell which one to change")
            target = parts[0]
        for m in [m for m in target.findall("metadata") if m.get("key") == key]:
            target.remove(m)
        if value is not None:
            ET.SubElement(target, "metadata", {"key": key, "value": value})
    try:
        got = ET.fromstring(after)
    except ET.ParseError as e:
        raise ProjectError(f"the edit left {MODEL_SETTINGS} unreadable ({e}); nothing was written") from e
    if _shape(got) != _shape(expected):
        keys = ", ".join(sorted({k for _, _, k in edits}))
        raise ProjectError(f"{MODEL_SETTINGS} is written in a form this tool can't edit safely "
                           f"(changing {keys} would not read back as intended); nothing was written")


def _as_list(v) -> list[str]:
    return [str(x) for x in v] if isinstance(v, list) else [str(v)]


def _set_print_wide(cfg: dict, key: str, value, presets, notes: list[str]) -> None:
    if key not in cfg:
        raise ProjectError(f"unknown setting {key!r}")
    old = cfg[key]
    if isinstance(value, (list, tuple)):
        if not isinstance(old, list) or len(value) != len(old):
            raise ProjectError(f"{key}: {len(value)} values for a setting with {len(old) if isinstance(old, list) else 1}")
        new = [str(v) for v in value]
    else:
        new = [value] * len(old) if isinstance(old, list) else value
    cfg[key] = new
    # Keep the slicer's own record of which process settings differ from the system preset.
    diff = cfg.get("different_settings_to_system")
    slicer = getattr(presets, "slicer", None)
    rebases = slicer is not None and slicer.rebases
    # A slicer that re-bases slices the file's value only if this record lists the setting: asking
    # for the value the file already holds is then a real change when the record doesn't list it
    if not isinstance(diff, list) or not diff or not all(isinstance(d, str) for d in diff) or (old == new and not rebases):
        return
    group = presets.group(key) if presets is not None else None

    def record(i: int, differs: bool) -> None:
        keys = [k for k in diff[i].split(";") if k]
        if differs and key not in keys:
            keys.append(key)
        elif not differs and key in keys:
            keys.remove(key)
        diff[i] = ";".join(sorted(keys))

    names = cfg.get("filament_settings_id") or []
    if group == "process" and getattr(presets, "found", True):
        record(0, not _same_values(new, presets.process_default(key), key))
    elif group == "filament" and isinstance(new, list) and names and len(diff) == len(names) + 2:
        # one entry per filament slot (times extruder variants), each against its own system preset
        per = len(new) // len(names) if len(new) % len(names) == 0 else 0
        for slot in range(len(names) if per else 0):
            system = presets.filament_default(slot, key)
            if system is not None:
                record(slot + 1, not _same_values(new[slot * per:(slot + 1) * per], system, key))
    elif old == new:
        return   # nothing asked to change, and nothing this record could say about it
    elif rebases and (
            (group == "printer" and getattr(presets, "printer", None)) or
            (group == "filament" and any(getattr(presets, "filaments", []) or []))):
        # The slicer brings every unlisted setting of a system preset back to the preset's value:
        # unrecorded, the change would be lost
        raise ProjectError(f"{key} can't be changed print-wide here: {slicer.name} would replace it with its "
                           f"{group} preset's value")
    else:
        notes.append(f"{key} is a {group or 'non-system'} setting; the slicer's list of changed "
                     "settings was left as is. Check that it shows as changed when you open the file.")


def _same_values(a, b, key: str) -> bool:
    """Equal as Bambu means it: every entry the same, numbers as numbers, and a percentage the
    same whether written "100%" or "100" (presets write the latter)."""
    from .settings import definition  # settings imports this module
    a, b = _as_list(a), _as_list(b) if b is not None else []
    if len(b) == 1 and len(a) > 1:
        b = b * len(a)
    if len(a) != len(b):
        return False
    percent = (definition(key) or {}).get("type") in ("coPercent", "coPercents")
    for x, y in zip(a, b):
        x, y = x.strip(), y.strip()
        if x == y:
            continue
        try:
            if (percent or x.endswith("%") == y.endswith("%")) and float(x.rstrip("%")) == float(y.rstrip("%")):
                continue
        except ValueError:
            pass
        return False
    return True


_OBJECT_RE = r'(<object id="{id}">)(.*?)(</object>)'
_META_ELEM = re.compile(r'([ \t]*)<metadata key="([^"]+)" value="[^"]*"\s*/>')
_KEY = re.compile(r"[A-Za-z0-9_]+\Z")   # what a setting's name is made of: it goes into the XML as it is
# In an attribute a tab or a line break written as itself is read back as a space
_ATTR = {'"': "&quot;", "\t": "&#9;", "\n": "&#10;", "\r": "&#13;"}


def _part_blocks(xml: str, object_id: str) -> list[str]:
    """The XML of each part (volume) of an object, its metadata included."""
    m = re.search(_OBJECT_RE.format(id=re.escape(object_id)), xml, flags=re.S)
    return re.findall(r"<part\b.*?</part>", m.group(2), flags=re.S) if m else []


def _set_object_extruder(xml: str, object_id: str, slot: str) -> str:
    """Change an object's own filament: only its existing extruder metadata, nothing else."""
    m = re.search(_OBJECT_RE.format(id=re.escape(object_id)), xml, flags=re.S)
    if not m:
        raise ProjectError(f"object {object_id} not found in {MODEL_SETTINGS}")
    body = m.group(2)
    head, sep, tail = body.partition("<part")
    new_head, n = re.subn(r'(<metadata key="extruder" value=")[^"]*(")', lambda e: e.group(1) + slot + e.group(2), head, count=1)
    if n != 1:
        raise ProjectError(f"object {object_id} names no filament of its own")
    return xml[:m.start(2)] + new_head + sep + tail + xml[m.end(2):]


def _set_object_setting(xml: str, object_id: str, key: str, value: str | None) -> str:
    """Set, replace or remove one per-object override in model_settings.config.

    Works on the object's own <metadata> elements wherever the line breaks are:
    Bambu Studio writes one per line (kept byte for byte), files made by other
    tools may put the whole config on one line.
    """
    if key in DESCRIPTIVE_KEYS:
        raise ProjectError(f"{key!r} is object metadata, not a setting")
    if not _KEY.match(key):
        raise ProjectError(f"{key!r} is not a setting's name")
    if value is not None and not isinstance(value, str):
        raise ProjectError(f"{key}: a per-object value is one text (\"80%,nil,nil\" for a list), not {value!r}")
    m = re.search(_OBJECT_RE.format(id=re.escape(object_id)), xml, flags=re.S)
    if not m:
        raise ProjectError(f"object {object_id} not found in {MODEL_SETTINGS}")
    body = m.group(2)
    head, sep, tail = body.partition("<part")
    elems = list(_META_ELEM.finditer(head))  # the object's own metadata, before its parts
    multiline = "\n" in head
    existing = [e for e in elems if e.group(2) == key]
    if value is None:
        for e in reversed(existing):
            a, b = e.span()
            if multiline and head[b:b + 1] == "\n":
                b += 1  # the whole line goes
            head = head[:a] + head[b:]
    else:
        elem = f'<metadata key="{key}" value="{escape(value, _ATTR)}"/>'
        if existing:
            e = existing[0]
            head = head[:e.start(2) - len('<metadata key="')] + elem + head[e.end():]
        else:
            name = next((e for e in elems if e.group(2) == "name"), None)
            if name is None:
                raise ProjectError(f"object {object_id} has no name metadata; refusing to edit")
            indent = name.group(1) if multiline else ""
            # keep Bambu's alphabetical order of the keys after the name ("extruder" included)
            after = [e for e in elems if e.start() > name.start()]
            before = next((e for e in after if e.group(2) > key), None)
            if before is not None:
                at = before.start()
                head = head[:at] + indent + elem + ("\n" if multiline else "") + head[at:]
            else:
                at = (after[-1] if after else name).end()
                head = head[:at] + ("\n" if multiline else "") + indent + elem + head[at:]
    new_body = head + sep + tail
    return xml[: m.start(2)] + new_body + xml[m.end(2):]


def _remove_part_setting(xml: str, object_id: str, part_id: str, key: str) -> str:
    """Remove one override from a part (a modifier, or one volume of the object)."""
    if key in DESCRIPTIVE_KEYS:
        raise ProjectError(f"{key!r} is part metadata, not a setting")
    m = re.search(_OBJECT_RE.format(id=re.escape(object_id)), xml, flags=re.S)
    if not m:
        raise ProjectError(f"object {object_id} not found in {MODEL_SETTINGS}")
    body = m.group(2)
    p = re.search(r'<part id="{}"[^>]*>(.*?)</part>'.format(re.escape(part_id)), body, flags=re.S)
    if not p:
        raise ProjectError(f"object {object_id} has no part {part_id}")
    inner = p.group(1)
    multiline = "\n" in inner
    for e in reversed([e for e in _META_ELEM.finditer(inner) if e.group(2) == key]):
        a, b = e.span()
        if multiline and inner[b:b + 1] == "\n":
            b += 1
        inner = inner[:a] + inner[b:]
    body = body[:p.start(1)] + inner + body[p.end(1):]
    return xml[: m.start(2)] + body + xml[m.end(2):]
