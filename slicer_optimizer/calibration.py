"""What test prints have shown on this printer: the calibration that limits the Colors adjustments.

Every adjustment that saves plastic on a multi-color print can also spoil it: too thin a
color skin lets the core show through, too little priming smears the last color into the
next. The app measures what each value would save, but recommends only values a test
print has shown to look right on this printer with these filaments. Each record is one
result: what was tested, the value, and how it looked.

    color_depth   a color over a core: "good" means no core showed through at that depth
    prime_volume  a filament after a tool change: "good" means it started cleanly

A color-depth record is about one color over one core: it says nothing about that color
over another core (a light skin that hides a white core can still show a black one), so
it only ever counts for the core it names. A prime-volume record is about the filament
alone.

Records live in one file for the whole app (calibration.json in the data folder), since a
printer and its filaments are the same whatever the project.
"""

from __future__ import annotations

import math
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path

from . import stores
from .fmt import safe_color

KINDS = ("color_depth", "prime_volume")
VERDICTS = ("good", "shows_core", "bad")


def filament_id(name: str | None, colour: str | None) -> str:
    """How a filament is recognized across projects: its preset name and color."""
    return f"{(name or '?').strip()}|{(colour or '?').strip().upper()}"


def _about(r: dict, kind: str, printer: str, surface: str | None, base: str | None) -> bool:
    """Whether a record is about this case. A color depth is about a color over a core: without
    a core to compare (None) nothing matches, and a record made over another core never does."""
    if surface is None or r["kind"] != kind or r["printer"] != printer or r["surface"] != surface:
        return False
    return kind != "color_depth" or (base is not None and r.get("base") == base)


def floor(records: list[dict], kind: str, printer: str, surface: str | None, base: str | None = None) -> float | None:
    """The smallest value recorded as good for this case, or None if nothing is.

    A good value counts only while no failed record sits at or above it: a deeper skin
    that showed the core makes a thinner "good" doubtful, so the floor moves up.
    `base` is the core for a color depth (required: None finds nothing); a prime volume
    has none.
    """
    mine = [r for r in records if _about(r, kind, printer, surface, base)]
    good = sorted(r["value"] for r in mine if r["verdict"] == "good")
    bad = [r["value"] for r in mine if r["verdict"] != "good"]
    for v in good:
        if not any(b >= v for b in bad):
            return v
    return None


def plate_floor(records: list[dict], kind: str, printer: str, surfaces: list[str], base: str | None = None) -> float | None:
    """The smallest value good for every surface (each color over the core, or each filament
    that starts after a tool change), or None while any of them has no good record."""
    floors = [floor(records, kind, printer, s, base) for s in surfaces]
    if not floors or any(f is None for f in floors):
        return None
    return max(floors)


def proven(value: float, kind: str, records: list[dict], printer: str, surfaces: list[str],
           base: str | None = None, safe: float | None = None) -> bool:
    """Whether a value has been shown to look right. `safe` is the value that needs no test
    (the file's own prime volume; color depth 0, no limit)."""
    if safe is not None and value == safe:
        return True
    if kind == "color_depth" and value == 0:
        return True
    f = plate_floor(records, kind, printer, surfaces, base)
    return f is not None and value >= f


def clean_labels(labels: dict | None) -> dict:
    """The names and colors kept with a record for the page to show: a color is kept only as
    a hex color (it ends up in a style attribute), a name only as text."""
    out = {}
    for role, label in (labels or {}).items():
        if isinstance(label, dict):
            name = label.get("name")
            out[str(role)] = {"name": name if isinstance(name, str) else None, "colour": safe_color(label.get("colour"))}
    return out


class Calibrations:
    """calibration.json: the records, added and removed from the Colors tab."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        # an unreadable file is set aside under a dated name (stores.read_json), never
        # written over by the next save: the records in it are test prints someone made
        data = stores.read_json(path, {}, "test-print records")
        records = data.get("records", [])
        records = records if isinstance(records, list) else []
        self.records: list[dict] = [r for r in records if _usable(r)]
        if len(self.records) < len(records):
            # records no floor can read (a value that isn't a number, a missing field): the file
            # as it was stays beside the store, so the next save doesn't lose them
            kept = _keep_copy(path)
            print(f"slicer-opt: {len(records) - len(self.records)} test-print record(s) in {path} couldn't be used; "
                  f"{kept}", file=sys.stderr, flush=True)

    def save(self) -> None:
        with self.lock:
            stores.write_json(self.path, {"records": self.records}, allow_nan=False)

    def add(self, kind: str, printer: str, surface: str, value: float, verdict: str, base: str | None = None,
            note: str = "", labels: dict | None = None) -> dict:
        if kind not in KINDS:
            raise ValueError(f"unknown kind of test: {kind}")
        if verdict not in VERDICTS:
            raise ValueError(f"unknown result: {verdict}")
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise ValueError("the value must be a number") from None
        if not math.isfinite(value) or value < 0:
            raise ValueError("the value must be a number, zero or more")
        if kind == "color_depth" and not base:
            raise ValueError("a color depth test is about a color over a core: name the core")
        rec = {"id": uuid.uuid4().hex[:10], "kind": kind, "printer": printer, "surface": surface,
               "base": base if kind == "color_depth" else None,
               "value": value, "verdict": verdict, "note": note, "date": time.strftime("%Y-%m-%d"),
               "labels": clean_labels(labels)}
        with self.lock:
            self.records.append(rec)
            self.save()
        return rec

    def remove(self, rid: str) -> None:
        with self.lock:
            self.records = [r for r in self.records if r["id"] != rid]
            self.save()

    def for_printer(self, printer: str) -> list[dict]:
        with self.lock:
            return [dict(r, labels=clean_labels(r.get("labels"))) for r in self.records if r["printer"] == printer]


def _usable(r) -> bool:
    """A stored record with everything the floors read (a hand-edited file may hold anything)."""
    return (isinstance(r, dict) and r.get("kind") in KINDS and r.get("verdict") in VERDICTS
            and isinstance(r.get("printer"), str) and isinstance(r.get("surface"), str) and isinstance(r.get("id"), str)
            and isinstance(r.get("value"), (int, float)) and not isinstance(r.get("value"), bool)
            and math.isfinite(r["value"]))


def _keep_copy(path: Path) -> str:
    bad = path.with_name(f"{path.name}.bad-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        shutil.copy2(path, bad)
        return f"the file as it was is kept as {bad.name}"
    except OSError:
        return "they are left out"
