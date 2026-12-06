"""Slice a Snapmaker project the way Snapmaker Orca opens it: up to date with the installed presets.

When the app opens a project it re-bases it: every setting comes from the
system presets the project names, except those the project lists as its own
changes (different_settings_to_system), which keep the project's values.
Settings no preset file names take the slicer's built-in defaults, and a few
legacy keys are ignored whatever a file says (overhang_totally_speed, for one,
always takes its built-in 10). A project saved by another version or another
machine therefore slices differently in the app than as the file has it.

The command line does the same with --uptodate when it is handed the presets
as files (without them it looks in a Bambu-only folder and changes nothing).
The files written here are the system presets with their parents and built-in
defaults folded in, each holding only its own kind of setting, named as the
project names them (the command line checks), and one filament file per slot
carrying the slot's color (the color is the project's, not a setting).

Measured on 03/12/2026 with Snapmaker Orca 2.4.2 on a painted figurine saved by
2.4.0 (owl, 2.5 million triangles): as the file has it the command line gave
462.24 g and 1d 5h 35m 19s, the app 441.70 g and 1d 4h 45m 9s; re-based, the
command line gave 442.02 g and 1d 4h 45m 41s with the app's settings except
the length of per-variant lists, the filament preset's new name, and the list
of changes. The command line's own repeats of the same file differ by up to
0.16 g and 15 s (tree supports).

A preset that isn't installed can't be handed over, and that kind of setting
then stays as the file has it. Measured on 06/12/2026 on a small column plate
with that project's settings (2.4.2): with its process preset renamed to one
that isn't installed the command line kept the file's bridge flow (0.8, the
preset says 1) and brought the printer and the filaments up to date; with one
of four filament presets unknown it refused three filament files ("size 3 not
equal to filament_count 4"), so no filament is brought up to date then and all
four kept the file's values (5044 s and 23.08 g against 4855 s and 22.50 g).
sources() decides what is handed over, for the files (plan), for what a slice
reports as missing, and for the values the app shows as current (Rebased). The
settings block at the end of that plate's G-code holds 590 settings that the
file or the presets name: 83 differ from the file (23 of them the file doesn't
have), 2 from Rebased's (the extruder colors, which the slicer sets to the
filaments', and the process preset's name).
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from . import presets, slicers

KINDS_FILE = Path(__file__).resolve().parent / "snapmaker_option_kinds.json"
IDENTITY = {"print_settings_id", "printer_settings_id", "filament_settings_id", "inherits_group",
            "different_settings_to_system"}
# Settings the slicer drops from any file it loads (handle_legacy's ignore list): whatever a
# project or a preset says, the built-in default applies. The process presets say 50 for the
# first, and the G-code's own settings block says 10.
LEGACY_IGNORED = frozenset({"overhang_totally_speed", "smooth_coefficient", "silent_mode", "filament_load_time",
                            "filament_unload_time"})


@lru_cache(maxsize=None)
def _kinds() -> dict[str, frozenset[str]]:
    data = json.loads(KINDS_FILE.read_text())
    return {k: frozenset(data[k]) for k in ("process", "filament", "machine")}


def option_kind(key: str, slicer: slicers.Slicer) -> str | None:
    """Which kind of preset holds a setting in this slicer: "process", "filament", "machine"."""
    if slicer is not slicers.SNAPMAKER:
        return None
    for kind, keys in _kinds().items():
        if key in keys:
            return kind
    return None


def flattened(kind: str, preset: str, file_name: str, slicer: slicers.Slicer, defaults: dict) -> dict | None:
    """A system preset as one file: built-in defaults for this kind's settings, then the preset
    and its parents. Named file_name, which is how the project names it."""
    resolved = presets.resolve(kind, preset, slicer)
    if resolved is None:
        return None
    keys = _kinds()[kind]
    out = {k: v for k, v in defaults.items() if k in keys and k not in presets.META_KEYS and k not in IDENTITY}
    out.update({k: v for k, v in resolved.items() if k not in IDENTITY})
    out.update(name=file_name, type=kind, **{"from": "system", "instantiation": "true"})
    return out


def _texts(value) -> list[str]:
    """A list setting as a list of texts; anything else (a damaged file) as none."""
    return [v if isinstance(v, str) else "" for v in value] if isinstance(value, list) else []


def sources(print_settings: dict, slicer: slicers.Slicer) -> dict:
    """The installed presets a re-base hands the slicer, and what it can't bring up to date:
    {"machine": (preset, named as) or None, "process": the same, "filaments": [(preset, named
    as), ...] or None, "missing": [text, ...]}.

    "named as" is how the project names the preset (the command line checks). The command
    line takes the filament presets all together or not at all, and nothing without the
    printer's or the process preset. "missing" says in words what this leaves as the file has
    it: each preset that isn't installed ("process X", "filament 2 Y"), and the filaments
    that are left out with it."""
    group = _texts(print_settings.get("inherits_group"))
    fil_ids = _texts(print_settings.get("filament_settings_id"))
    names = presets.system_names(print_settings, slicer)
    machine_as = (group[-1] if group and group[-1] else None) or print_settings.get("printer_settings_id")
    process_as = (group[0] if group and group[0] else None) or print_settings.get("print_settings_id")
    out: dict = {"missing": []}
    out["machine"] = (names["machine"], machine_as) if names["machine"] else None
    out["process"] = (names["process"], process_as) if names["process"] else None
    if out["machine"] is None:
        out["missing"].append(f"printer {machine_as}")
    if out["process"] is None:
        out["missing"].append(f"process {process_as}")
    fils, absent = [], []
    for i, own in enumerate(fil_ids):
        parent = group[i + 1] if i + 1 < len(group) - 1 and group[i + 1] else ""
        as_named = parent or own
        if names["filaments"][i]:
            fils.append((names["filaments"][i], as_named))
        else:
            absent.append(i + 1)
            out["missing"].append(f"filament {i + 1} {as_named}")
    if out["machine"] is None and out["process"] is None:
        if fils:
            out["missing"].append("the filaments too (nothing is brought up to date without the printer's "
                                  "or the process preset)")
        fils = None
    elif absent:
        if fils:
            out["missing"].append("the other filaments too (their presets are taken all together or not at all)")
        fils = None
    out["filaments"] = fils
    return out


def missing(print_settings: dict, slicer: slicers.Slicer) -> list[str]:
    """What a slice of this project is not brought up to date with (see sources); [] for a
    slicer that doesn't re-base."""
    return list(sources(print_settings, slicer)["missing"]) if slicer.rebases else []


def plan(print_settings: dict, slicer: slicers.Slicer, defaults: dict) -> dict:
    """What a re-base would load: {"machine": dict|None, "process": dict|None,
    "filaments": [dict, ...] or None, "missing": [what isn't brought up to date]}."""
    src = sources(print_settings, slicer)
    colours = _texts(print_settings.get("filament_colour"))
    out: dict = {"missing": list(src["missing"])}
    for kind in ("machine", "process"):
        out[kind] = flattened(kind, *src[kind], slicer, defaults) if src[kind] else None
    fils = None
    if src["filaments"] is not None:
        fils = []
        for i, (preset, as_named) in enumerate(src["filaments"]):
            f = flattened("filament", preset, as_named, slicer, defaults)
            if i < len(colours):
                f["filament_colour"] = [colours[i]]
            fils.append(f)
    out["filaments"] = fils
    return out


def arguments(print_settings: dict, slicer: slicers.Slicer, defaults: dict, folder: Path) -> list[str]:
    """Command-line arguments that re-base the project, with their preset files written into
    folder; [] when the slicer doesn't re-base or neither the printer's nor the process
    preset is a system one."""
    if not slicer.rebases:
        return []
    p = plan(print_settings, slicer, defaults)
    settings = []
    for kind in ("machine", "process"):
        if p[kind] is not None:
            f = folder / f"uptodate-{kind}.json"
            f.write_text(json.dumps(p[kind]))
            settings.append(str(f))
    args = []
    if settings:
        args += ["--uptodate", "--uptodate-settings", ";".join(settings)]
        if p["filaments"]:
            files = []
            for i, fil in enumerate(p["filaments"]):
                f = folder / f"uptodate-filament{i + 1}.json"
                f.write_text(json.dumps(fil))
                files.append(str(f))
            args += ["--uptodate-filaments", ";".join(files)]
    return args


class Rebased:
    """A project's print-wide settings as the slicer slices them once re-based, one at a time.

    The same presets as plan() hands over (sources), without writing the files: a setting
    comes from its kind's installed preset (or the built-in default when no preset names
    it), unless the project lists it as its own change or that preset isn't handed over;
    then the file's value stands. A filament setting is put together slot by slot."""

    def __init__(self, print_settings: dict, slicer: slicers.Slicer):
        self.settings = print_settings
        self.slicer = slicer
        src = sources(print_settings, slicer)
        self.missing: list[str] = src["missing"]
        self._presets = {kind: presets.resolve(kind, src[kind][0], slicer) if src[kind] else None
                         for kind in ("machine", "process")}
        self._filaments = ([presets.resolve("filament", name, slicer) or {} for name, _ in src["filaments"]]
                           if src["filaments"] else None)
        # different_settings_to_system: [process, one per filament slot, printer]
        diff = [set(d.split(";")) - {""} for d in _texts(print_settings.get("different_settings_to_system"))]
        self._own = {"process": diff[0] if diff else set(), "machine": diff[-1] if len(diff) > 1 else set()}
        self._own_filament = diff[1:-1]
        self._builtin: dict | None = None

    def _defaults(self) -> dict:
        if not self._builtin:   # an empty answer (the export failed) is asked for again
            from . import slicing  # slicing imports this module
            self._builtin = slicing.builtin_defaults(self.slicer)
        return self._builtin

    def _from_preset(self, kind: str, resolved: dict, key: str) -> tuple[bool, object]:
        """Whether flattened() would put the setting in this preset's file, and with which value."""
        if key in resolved:
            return True, resolved[key]
        if key in _kinds()[kind] and key in self._defaults():
            return True, self._defaults()[key]
        return False, None

    def value(self, key: str):
        mine = self.settings.get(key)
        if key in IDENTITY or key in presets.META_KEYS:
            return mine
        if key in LEGACY_IGNORED:
            builtin = self._defaults().get(key)
            return mine if builtin is None else builtin
        for kind in ("machine", "process"):
            resolved = self._presets[kind]
            if resolved is None or key in self._own[kind]:
                continue
            found, value = self._from_preset(kind, resolved, key)
            if found:
                return value
        if not self._filaments or key == "filament_colour":   # the color is the project's, in every file
            return mine
        slots = [self._from_preset("filament", resolved, key) for resolved in self._filaments]
        if not any(found for found, _ in slots):
            return mine
        n = len(slots)
        per = len(mine) // n if isinstance(mine, list) and len(mine) % n == 0 else None
        out: list = []
        for i, (found, value) in enumerate(slots):
            own = self._own_filament[i] if i < len(self._own_filament) else set()
            if found and key not in own:
                out += value if isinstance(value, list) else [value]
            elif per is not None:   # this slot keeps the file's own entries
                out += mine[i * per:(i + 1) * per]
            else:
                return mine         # the file's value can't be told apart slot by slot
        return out
