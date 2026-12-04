"""The slicers' system presets, read from their app bundles.

Presets live in Contents/Resources/profiles/<vendor>/<process|filament|machine>/<name>.json
and inherit from each other through "inherits". Resolving the chain gives the
system value of every setting, and tells process, filament and printer keys apart.

Every function takes the slicer whose presets to read (Bambu Studio's by
default). Some Snapmaker files start with a UTF-8 byte-order mark, and presets
can be renamed ("renamed_from" names the old name a project may still carry).
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from . import slicers

META_KEYS = {"name", "inherits", "from", "type", "setting_id", "instantiation", "description",
             "renamed_from", "version", "is_custom_defined", "include"}

VENDOR = "BBL"  # Bambu Lab's own folder, searched first for Bambu Studio


def profiles_root(slicer: slicers.Slicer | None = None) -> Path:
    return (slicer or slicers.BAMBU).profiles()


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


@lru_cache(maxsize=None)
def _vendors(kind: str, slicer: slicers.Slicer = slicers.BAMBU) -> dict[str, dict[str, Path]]:
    """Each vendor's presets of this kind by name, the slicer's own vendor first."""
    out: dict[str, dict[str, Path]] = {}
    root = profiles_root(slicer)
    if root.is_dir():
        for vendor in sorted(root.iterdir(), key=lambda v: (v.name != slicer.vendor, v.name)):
            folder = vendor / kind
            if folder.is_dir():
                out[vendor.name] = {f.stem: f for f in folder.glob("*.json")}
    return out


@lru_cache(maxsize=None)
def _renamed(kind: str, slicer: slicers.Slicer = slicers.BAMBU) -> dict[str, str]:
    """Old preset names (renamed_from) to the current ones, in the slicer's own vendor folder."""
    out: dict[str, str] = {}
    for name, path in _vendors(kind, slicer).get(slicer.vendor, {}).items():
        try:
            old = _read(path).get("renamed_from")
        except (OSError, ValueError):
            continue
        for o in (old.split(";") if isinstance(old, str) else old or []):
            if o.strip():
                out.setdefault(o.strip(), name)
    return out


def _find(kind: str, name: str, vendor: str | None = None,
          slicer: slicers.Slicer = slicers.BAMBU) -> tuple[str, Path] | None:
    """A preset file: in this vendor's folder when given, else the first vendor that has it."""
    vendors = _vendors(kind, slicer)
    if vendor in vendors and name in vendors[vendor]:
        return vendor, vendors[vendor][name]
    for v, found in vendors.items():
        if name in found:
            return v, found[name]
    return None


def find(kind: str, name: str | None, slicer: slicers.Slicer | None = None,
         vendor_only: bool = False) -> str | None:
    """The current name of a system preset (following a rename), or None if it isn't one."""
    slicer = slicer or slicers.BAMBU
    if not name:
        return None
    own = _vendors(kind, slicer).get(slicer.vendor, {})
    if name in own:
        return name
    if (new := _renamed(kind, slicer).get(name)) is not None:
        return new
    if vendor_only:
        return None
    return name if _find(kind, name, None, slicer) is not None else None


@lru_cache(maxsize=None)
def resolve(kind: str, name: str | None, slicer: slicers.Slicer = slicers.BAMBU) -> dict | None:
    """Merged settings of a system preset and its ancestors, or None if it isn't a system preset.

    A preset inherits within its own vendor's folder, as the slicer resolves it:
    base presets such as fdm_process_common exist under many vendors with
    different values (looked up by name alone, Anker's was found first).
    """
    if not name:
        return None
    merged: dict = {}
    seen = set()
    current = name
    vendor = None
    while current and current not in seen:
        seen.add(current)
        found = _find(kind, current, vendor, slicer)
        if found is None:
            if current == name:
                return None
            break
        vendor, path = found
        data = _read(path)
        for k, v in data.items():
            merged.setdefault(k, v)
        current = data.get("inherits")
    return {k: v for k, v in merged.items() if k not in META_KEYS}


def clear_cache() -> None:
    """Forget the presets read so far (after a slicer update, and in tests that move the profiles)."""
    _vendors.cache_clear()
    _renamed.cache_clear()
    resolve.cache_clear()


def standalone(kind: str, name: str, slicer: slicers.Slicer = slicers.BAMBU) -> dict:
    """A system preset with its parents folded in, as a preset file the command line can load.

    Given a preset file, the command line doesn't load the presets it inherits
    from: settings the file itself doesn't name come out as the built-in
    defaults (0.20mm Standard @BBL P2S exported with 0.4 mm lines and 4 top
    shells instead of 0.42 mm and 5; Bambu PLA Basic with no density, so 0 g).
    """
    resolved = resolve(kind, name, slicer)
    if resolved is None:
        raise ValueError(f"no system {kind} preset named {name!r}")
    out = {k: v for k, v in resolved.items() if k != "inherits"}
    out.update(name=name, type=kind, **{"from": "system", "instantiation": "true"})
    return out


def system_names(print_settings: dict, slicer: slicers.Slicer | None = None) -> dict:
    """The system presets a project's settings are based on, as the slicer reads them
    (inherits_group names the parent of a user preset; renamed presets are followed):
    {"process": name, "machine": name, "filaments": [name, ...]}, None where it isn't one."""
    slicer = slicer or slicers.BAMBU
    group = print_settings.get("inherits_group") or []
    fil_ids = print_settings.get("filament_settings_id") or []
    def pick(i: int, own) -> str | None:
        parent = group[i] if i < len(group) else ""
        return parent or own or None
    process = pick(0, print_settings.get("print_settings_id"))
    machine = (group[-1] if group and group[-1] else None) or print_settings.get("printer_settings_id")
    return {
        "process": find("process", process, slicer),
        "machine": find("machine", machine, slicer),
        "filaments": [find("filament", pick(i + 1, n), slicer) for i, n in enumerate(fil_ids)],
    }


class SystemPresets:
    """The system presets a project was built on (process, printer, one filament per slot)."""

    def __init__(self, print_settings: dict, slicer: slicers.Slicer | None = None):
        self.slicer = slicer or slicers.BAMBU
        names = system_names(print_settings, self.slicer)
        self.names = names
        self.process = resolve("process", names["process"], self.slicer) or {}
        self.printer = resolve("machine", names["machine"], self.slicer) or {}
        self.filaments = [resolve("filament", n, self.slicer) or {} for n in names["filaments"]]

    @property
    def found(self) -> bool:
        return bool(self.process)

    def group(self, key: str) -> str | None:
        if key in self.process:
            return "process"
        if any(key in f for f in self.filaments):
            return "filament"
        if key in self.printer:
            return "printer"
        from . import rebase
        kind = rebase.option_kind(key, self.slicer)
        if kind is not None:
            return {"machine": "printer"}.get(kind, kind)
        from . import settings  # settings no preset file names: by the tab Bambu shows them in
        place = settings.place(key)
        return {"Process": "process", "Filament": "filament"}.get(place[0]) if place else None

    def _builtin(self, key: str):
        from . import slicing
        return slicing.builtin_defaults(self.slicer).get(key)

    def process_default(self, key: str):
        """The process preset's value, or the slicer's built-in default when no preset file names it."""
        if key in self.process or not self.found:
            return self.process.get(key)
        return self._builtin(key)

    def filament_default(self, slot: int, key: str):
        """The system value for this filament slot (0-based), or None if its preset isn't a system one."""
        if slot >= len(self.filaments) or not self.filaments[slot]:
            return None
        if key in self.filaments[slot]:
            return self.filaments[slot][key]
        return self._builtin(key)
