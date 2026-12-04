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
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from . import presets, slicers

KINDS_FILE = Path(__file__).resolve().parent / "snapmaker_option_kinds.json"
IDENTITY = {"print_settings_id", "printer_settings_id", "filament_settings_id", "inherits_group",
            "different_settings_to_system"}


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


def plan(print_settings: dict, slicer: slicers.Slicer, defaults: dict) -> dict:
    """What a re-base would load: {"machine": dict|None, "process": dict|None,
    "filaments": [dict, ...] or None, "missing": [what isn't a system preset]}."""
    group = print_settings.get("inherits_group") or []
    fil_ids = print_settings.get("filament_settings_id") or []
    colours = print_settings.get("filament_colour") or []
    names = presets.system_names(print_settings, slicer)
    machine_as = (group[-1] if group and group[-1] else None) or print_settings.get("printer_settings_id")
    process_as = (group[0] if group and group[0] else None) or print_settings.get("print_settings_id")
    out: dict = {"missing": []}
    out["machine"] = flattened("machine", names["machine"], machine_as, slicer, defaults) if names["machine"] else None
    out["process"] = flattened("process", names["process"], process_as, slicer, defaults) if names["process"] else None
    if out["machine"] is None:
        out["missing"].append(f"printer {machine_as}")
    if out["process"] is None:
        out["missing"].append(f"process {process_as}")
    fils = []
    for i, own in enumerate(fil_ids):
        parent = group[i + 1] if i + 1 < len(group) - 1 and group[i + 1] else ""
        as_named = parent or own
        f = flattened("filament", names["filaments"][i], as_named, slicer, defaults) if names["filaments"][i] else None
        if f is None:
            out["missing"].append(f"filament {i + 1} {as_named}")
            fils = None
            break
        if i < len(colours):
            f["filament_colour"] = [colours[i]]
        fils.append(f)
    out["filaments"] = fils
    return out


def arguments(print_settings: dict, slicer: slicers.Slicer, defaults: dict, folder: Path) -> list[str]:
    """Command-line arguments that re-base the project, with their preset files written into
    folder; [] when the slicer doesn't re-base or none of the presets is a system one."""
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
