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
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

PROJECT_SETTINGS = "Metadata/project_settings.config"
MODEL_SETTINGS = "Metadata/model_settings.config"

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
        """`data`: the file's bytes, read once. Reading and rebuilding then use this
        snapshot even if the file changes on disk (Bambu Studio saving over it)."""
        self.path = Path(path)
        self._presets = presets
        self._data = data
        self.notes: list[str] = []  # remarks from the last build()
        try:
            with zipfile.ZipFile(self._source()) as z:
                names = set(z.namelist())
                if PROJECT_SETTINGS not in names or MODEL_SETTINGS not in names:
                    raise ProjectError(f"{self.path.name} is not a Bambu Studio or Snapmaker Orca project "
                                       f"(no {PROJECT_SETTINGS} or {MODEL_SETTINGS})")
                self._print_raw = z.read(PROJECT_SETTINGS)
                self._model_raw = z.read(MODEL_SETTINGS)
        except zipfile.BadZipFile as e:
            raise ProjectError(f"{self.path.name} is not a .3mf (zip) file: {e}") from e
        self.print_settings: dict = json.loads(self._print_raw)
        self._model_xml = self._model_raw.decode("utf-8")
        self.objects, self.plates = _parse_model(self._model_xml)
        self._slicer = None

    def _source(self):
        return io.BytesIO(self._data) if self._data is not None else self.path

    def source_bytes(self) -> bytes:
        """The project file as loaded (the snapshot, or the file as it is now)."""
        return self._data if self._data is not None else self.path.read_bytes()

    # ---- reading -------------------------------------------------------------

    @property
    def studio_version(self) -> str | None:
        """The version of the slicer that saved the file."""
        return self.print_settings.get("version")

    @property
    def application(self) -> str | None:
        """The program that saved the file, as its 3D model says ("Snapmaker_Orca-2.4.0")."""
        from . import slicers
        return slicers.application(self._data, None if self._data is not None else self.path)

    @property
    def slicer(self):
        """The slicer this project is sliced with (slicers.BAMBU or slicers.SNAPMAKER)."""
        if self._slicer is None:
            from . import slicers
            self._slicer = slicers.for_project(self.print_settings, self.application)
        return self._slicer

    @property
    def presets(self):
        """System presets this project is based on (empty if they can't be found)."""
        if self._presets is None:
            from .presets import SystemPresets
            self._presets = SystemPresets(self.print_settings, self.slicer)
        return self._presets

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
        return (self.print_settings.get(key), "print-wide")

    def used(self, key: str):
        """The print-wide value the slicer slices with.

        For Bambu Studio that is the file's value. A re-basing slicer (Snapmaker Orca)
        takes the installed preset's value for every setting the file doesn't list as
        its own change, so there the file's value can differ from what is sliced."""
        return self.print_settings.get(key)

    def variants(self) -> list[str]:
        """The extruder variants per-variant lists have one entry for (Bambu P2S: Standard, High Flow,
        E3D High Flow; Snapmaker U1: standard, high_flow)."""
        ps = self.print_settings
        return list(ps.get("print_extruder_variant") or ps.get("printer_flow_support")
                    or ps.get("process_flow_support") or [])

    def variant_index(self) -> int:
        """Which entry of a per-extruder-variant list applies."""
        ps = self.print_settings
        variants = self.variants()
        if ps.get("print_extruder_variant"):
            want = f"{(ps.get('extruder_type') or ['Direct Drive'])[0]} {(ps.get('nozzle_volume_type') or ['Standard'])[0]}"
        else:
            nv = ps.get("nozzle_volume_type") or ["standard"]
            want = nv[0] if isinstance(nv, list) else nv
        return variants.index(want) if want in variants else 0

    def active(self, value):
        """The value that applies to this printer: one entry of a per-variant list, else the value itself."""
        if not isinstance(value, list):
            return value
        n = len(self.variants())
        if n > 1 and len(value) == n:
            return value[self.variant_index()]
        return value[0] if len(set(map(str, value))) == 1 else value

    def filament_value(self, key: str, obj: Obj):
        """A filament setting's value for the object's filament slot and the active variant."""
        value = self.print_settings.get(key)
        names = self.print_settings.get("filament_settings_id") or []
        if not isinstance(value, list) or not names:
            return value
        slot = int(obj.extruder or "1") - 1
        nvar = len(self.variants()) or 1
        if len(value) == len(names) * nvar:
            return value[slot * nvar + self.variant_index()]
        if len(value) == len(names):
            return value[slot]
        return self.active(value)

    def filament_for(self, obj: Obj) -> dict:
        """Filament preset name and max volumetric speed for the object's extruder slot."""
        slot = int(obj.extruder or "1") - 1
        names = self.print_settings.get("filament_settings_id") or []
        flows = self.print_settings.get("filament_max_volumetric_speed") or []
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
            elif ch.key == BASE_FILAMENT:
                self._check_base_filament(ch)
                xml = _set_object_extruder(xml, ch.object_id, str(ch.value))
            else:
                self.object(ch.object_id)  # raises for an unknown id
                xml = _set_object_setting(xml, ch.object_id, ch.key, ch.value)
        replaced = {}
        if cfg is not None:
            replaced[PROJECT_SETTINGS] = (json.dumps(cfg, indent=4, ensure_ascii=False) + "\n").encode("utf-8")
        if xml != self._model_xml:
            replaced[MODEL_SETTINGS] = xml.encode("utf-8")
        buf = io.BytesIO()
        with zipfile.ZipFile(self._source()) as zin, zipfile.ZipFile(buf, "w") as zout:
            for info in zin.infolist():
                data = replaced.get(info.filename)
                if data is None:
                    data = zin.read(info.filename)
                zout.writestr(info, data)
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
        if dest.exists() and dest.resolve() == self.path.resolve():
            raise ProjectError("refusing to overwrite the source project; pick another file name")
        if dest.exists() and not overwrite:
            raise ProjectError(f"{dest} already exists")
        return write_bytes_atomic(dest, self.build(changes))


def write_bytes_atomic(dest: Path, data: bytes) -> Path:
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    return dest


# ---- helpers -----------------------------------------------------------------


def _metadata(elem) -> dict[str, str]:
    return {m.get("key"): m.get("value", "") for m in elem.findall("metadata") if m.get("key") is not None}


def _parse_model(xml: str) -> tuple[list[Obj], list[Plate]]:
    root = ET.fromstring(xml)
    objects = []
    for o in root.findall("object"):
        md = _metadata(o)
        parts = []
        for p in o.findall("part"):
            pmd = _metadata(p)
            parts.append(Part(p.get("id", ""), pmd.get("name", ""),
                              {k: v for k, v in pmd.items() if k not in DESCRIPTIVE_KEYS}))
        objects.append(Obj(o.get("id", ""), md.get("name", ""), md.get("extruder"),
                           {k: v for k, v in md.items() if k not in DESCRIPTIVE_KEYS}, parts))
    plates = []
    for pl in root.findall("plate"):
        md = _metadata(pl)
        ids = []
        for mi in pl.findall("model_instance"):
            imd = _metadata(mi)
            if "object_id" in imd:
                ids.append(imd["object_id"])
        plates.append(Plate(int(md.get("plater_id", len(plates) + 1)), md.get("plater_name", ""), ids,
                            {k: v for k, v in md.items() if k not in PLATE_BOOKKEEPING}))
    return objects, plates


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
    if not isinstance(diff, list) or not diff or old == new:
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
    slicer = getattr(presets, "slicer", None)
    if group == "process" and getattr(presets, "found", True):
        record(0, not _same_values(new, presets.process_default(key), key))
    elif group == "filament" and isinstance(new, list) and names and len(diff) == len(names) + 2:
        # one entry per filament slot (times extruder variants), each against its own system preset
        per = len(new) // len(names) if len(new) % len(names) == 0 else 0
        for slot in range(len(names) if per else 0):
            system = presets.filament_default(slot, key)
            if system is not None:
                record(slot + 1, not _same_values(new[slot * per:(slot + 1) * per], system, key))
    elif slicer is not None and slicer.rebases and (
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
        elem = f'<metadata key="{key}" value="{escape(value, {chr(34): "&quot;"})}"/>'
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
